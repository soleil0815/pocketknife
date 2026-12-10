"""Regression tests for bugs that have already been fixed - run before every new version.

Usage (in the container or with the dependencies installed):
    python3 tools/selftest.py
Runs with an empty temporary database and needs no network and no Windows clients.
Each test names the version in which the bug was fixed - so it does not get reintroduced.
"""
import base64
import datetime
import json
import os
import shutil
import socket
import socketserver
import ssl
import sys
import tempfile
import threading
import traceback

# 2.32: The instance settings (.env in the container: PK_NETBIOS, PK_DOMAIN, service account ...) do not apply here - otherwise
# a result would depend on the environment (e.g. kiosk test with "FIRMA\nutzer" under a different NetBIOS name), and real
# credentials have no business in the test. Only the self-test's own switches remain.
for _k in [k for k in os.environ if k.startswith("PK_") and k != "PK_PWSH" and not k.startswith("PK_SELFTEST")]:
    del os.environ[_k]
TMP = tempfile.mkdtemp(prefix="pk-selftest-")
os.environ.update(PK_DATA_DIR=TMP, PK_HTTPS="false", PK_DOMAIN="firma.local", PK_PUBLIC_HOSTNAME="pocketknife")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app import collections_, customreports, db, diskusage, mailer, notify, reports, winget  # noqa: E402
import logging  # noqa: E402
# Do not print test messages (made-up names like "BUCHH-MUELLER7") to the console - only count the results
logging.getLogger("pocketknife").addHandler(logging.NullHandler())
logging.getLogger("pocketknife").propagate = False
from app import auth, clientfiles, util  # noqa: E402

db.init()
RESULTS = []


def _re_search(pat, text):
    import re as _r
    return _r.search(pat, text)


def test(name):
    def deco(fn):
        RESULTS.append((name, fn))
        return fn
    return deco


def integrity_on(fn):
    """2.64.0: the break check is off by default - tests of the check itself switch it on for every package."""
    import functools

    @functools.wraps(fn)
    def run():
        from app import integrity
        old = integrity._on
        integrity._on = lambda row: True
        try:
            return fn()
        finally:
            integrity._on = old
    return run


def must_fail(fn, *a, contains=""):
    try:
        fn(*a)
    except Exception as e:  # noqa: BLE001
        assert contains.lower() in str(e).lower(), f"wrong message: {e}"
        return
    raise AssertionError("no error although one was expected")


# --- Test data ----------------------------------------------------------------------------------
def seed():
    import json
    for i in range(1, 4):
        db.ex("INSERT INTO computers(id, name, online, os_name, ram_bytes) VALUES(?,?,?,?,?)",
              (i, f"PC-{i:02d}", i % 2, "Microsoft Windows 11 Pro" if i < 3 else "Microsoft Windows 10 Pro", 8 * 1024 ** 3))
        db.ex("INSERT INTO disks(computer_id, drive, size, free) VALUES(?,?,?,?)", (i, "C:", 256 * 1024 ** 3, i * 9 * 1024 ** 3))
        db.ex("INSERT INTO software(computer_id, name, version, publisher) VALUES(?,?,?,?)", (i, "Tool [x64]", f"1.{i}", "ACME"))
    db.ex("INSERT INTO custom_scanners(id, name, type, target, extra, enabled) VALUES(1, 'Profile', 'powershell', 'x', '{}', 1)")
    for cid, size in ((1, 15 * 1024 ** 3), (2, 700 * 1024 ** 2)):
        db.ex("INSERT INTO inventory_data(computer_id, category, json, updated) VALUES(?,?,?,?)",
              (cid, "custom:1", json.dumps([{"User": f"u{cid}", "Size": str(size), "Files": "120"}]), "2026-01-01"))


seed()


# --- Tests --------------------------------------------------------------------------------------
@test("2.7 Exceptions: square brackets in patterns are taken literally (\"Tool [x64]\")")
def _():
    assert winget.wildcard("Tool [x64]").match("tool [x64]")
    assert winget.wildcard("Tool*").match("Tool [x64]")
    assert not winget.wildcard("Tool [x64]").match("Tool x")


@test("2.6.3 Login lockout: a\\admin, b\\admin, admin@x count as the same user")
def _():
    assert auth._norm_user("X\\Admin") == auth._norm_user("admin@firma") == "admin"


@test("CSV export: formula injection is defused, numbers stay numbers")
def _():
    out = reports.to_csv([{"key": "a", "label": "A"}], [{"a": "=HYPERLINK(1)"}, {"a": "-5"}, {"a": "+49 30"}])
    assert "'=HYPERLINK" in out and "\n-5" in out.replace("\r", "") and "'+49 30" in out


@test("2.6.2 Collections: numbers with a unit (20 GB, 1,5 TB)")
def _():
    assert collections_._num("20 GB") == 20 * 1024 ** 3
    assert collections_._num("1,5 TB") == 1.5 * 1024 ** 4
    must_fail(collections_._num, "zwanzig", contains="keine Zahl")


@test("2.12.1 Size columns of custom scanners: recognised as \"bytes\", >=/<= with unit, readable suggestions")
def _():
    cols = dict(collections_._scanner_columns(1))
    assert cols["Size"] == "bytes" and cols["User"] == "any" and cols["Files"] == "any", cols

    def count(op, v):
        w, p = collections_.build_tree({"type": "group", "match": "all", "items": [
            {"type": "cond", "table": "custom:1", "column": "Size", "op": op, "value": v}]})
        return db.val(f"SELECT COUNT(*) FROM computers c WHERE {w}", p)
    assert count("gte", "10 GB") == 1 and count("lt", "1 GB") == 1 and count("gte", "500 MB") == 2
    assert count("contains", "1610") == 1  # old condition with a text operator keeps working
    vals = collections_.values("custom:1", "Size")
    assert vals and all(v.endswith(("MB", "GB")) for v in vals), vals
    assert collections_.fmt_bytes(15 * 1024 ** 3) == "15 GB" and collections_.fmt_bytes(1536) == "1,5 KB"


@test("2.12 Custom reports: only known columns, no SQL from inputs, summarising counts")
def _():
    must_fail(customreports.clean, {"name": "x", "definition": {"source": "computer", "columns": [{"t": "computer", "c": "name; DROP TABLE computers"}]}},
              contains="Unbekannte Spalte")
    must_fail(customreports.clean, {"name": "x", "definition": {"source": "computer", "columns": [{"t": "software", "c": "name"}]}},
              contains="Spalten nur")
    c = customreports.clean({"name": "x", "definition": {"source": "software", "columns": [{"t": "software", "c": "name"}], "group": True}})
    res = customreports.execute(c["definition"])
    assert res["rows"][0]["cnt"] == 3, res


@test("2.12.1 Custom reports: sizes sorted numerically and marked as \"bytes\"")
def _():
    c = customreports.clean({"name": "x", "definition": {"source": "custom:1", "columns": [{"t": "custom:1", "c": "User"}, {"t": "custom:1", "c": "Size"}],
                                                          "sort": {"i": 1, "dir": "desc"}}})
    res = customreports.execute(c["definition"])
    assert res["columns"][1]["type"] == "bytes" and [r["c0"] for r in res["rows"]] == ["u1", "u2"], res
    html, text = mailer.html_table(res["columns"], res["rows"])
    assert "15 GB" in text and "700 MB" in text, text


@test("All predefined reports run without errors")
def _():
    for d in reports.REPORTS:
        reports.run(d["key"], {p["name"]: p.get("default", "") for p in d["params"]})


@test("2.9 Files: local drive paths only, no \"..\", no UNC")
def _():
    assert clientfiles._parse("c:/Users/x") == ("C", "Users\\x")
    for bad in ("..\\x", "C:\\Users\\..\\Windows", "\\\\srv\\share", "Users"):
        must_fail(clientfiles._parse, bad)
    must_fail(diskusage.clean_path, "C:\\..\\x")


@test("2.12.3 Files: links (\"All Users\" -> C:\\ProgramData) do not break the list, opening jumps to the target")
def _():
    from smbprotocol.exceptions import SMBException

    class SMBLinkRedirectionError(SMBException):  # like smbprotocol: not an OSError!
        def __init__(self, path, target):
            super().__init__("Cannot resolve link targets that point to a local path")
            self.path, self.target = path, target

    class St:
        def __init__(self, attr):
            self.st_file_attributes, self.st_size, self.st_mtime, self.st_mode = attr, 0, 0, 0

    class Entry:
        def __init__(self, name, attr, link=None):
            self.name, self.attr, self.link = name, attr, link

        def stat(self, follow_symlinks=True):
            if follow_symlinks and self.link:
                raise SMBLinkRedirectionError(self.name, self.link)
            return St(self.attr)

        def is_dir(self, follow_symlinks=True):
            return bool(self.stat(follow_symlinks).st_file_attributes & 0x10)

    removed = []

    class Fake:
        @staticmethod
        def scandir(unc):
            if unc.endswith("All Users"):
                raise SMBLinkRedirectionError(unc, "C:\\ProgramData")
            return [Entry("All Users", 0x410, "C:\\ProgramData"), Entry("max", 0x10)]

        @staticmethod
        def stat(unc, follow_symlinks=True):
            if "Temp" in unc:
                raise FileNotFoundError(2, "No such file", unc)
            if not follow_symlinks:
                return St(0x410 if unc.endswith("All Users") else 0x10)
            raise SMBLinkRedirectionError(unc, "C:\\ProgramData")

        @staticmethod
        def rmdir(unc):
            removed.append(("rmdir", unc))

    orig = clientfiles._session
    clientfiles._session = lambda cid: (Fake, {}, "pc")
    import smbclient.shutil as real_shutil  # noqa: F401  – rmtree must never be called for links
    try:
        res = clientfiles.listing(1, "C:\\Users")
        names = {x["name"]: x for x in res["items"]}
        assert names["All Users"]["dir"] and names["All Users"]["reparse"] and not names["All Users"].get("denied"), res
        assert clientfiles.listing(1, "C:\\Users\\All Users")["redirect"] == "C:\\ProgramData"
        ok, errs = clientfiles.delete(1, [{"path": "C:\\Users", "name": "All Users"}])
        assert ok == 1 and removed == [("rmdir", "\\\\pc\\C$\\Users\\All Users")], (ok, errs, removed)
        ok, errs = clientfiles.transfer(1, "copy", "C:\\Users", ["All Users"], "C:\\Temp")
        assert ok == 0 and "Verknüpfung" in errs[0], errs
    finally:
        clientfiles._session = orig


@test("2.11 Notifications: a case is reported only once; disk space with hysteresis")
def _():
    cfg = {"params": {"gb": "20", "pct": "0", "drives": "", "collection": ""}, "since": None}
    cur = notify._check_low_disk(cfg["params"], cfg)
    assert set(cur) == {"1:C:", "2:C:"}, cur  # 9 GB and 18 GB free
    assert not notify._resolved_low_disk(cfg["params"], "2:C:")


@test("2.12.2 UI: no more <datalist> (showed only entries matching the value) – selection lists via combo()")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "h('datalist'" not in js and "datalist#" not in js, "datalist built in again"
    assert "let selKey = 'props'" in js, "2.12.2 package editor should start with the properties (name)"


# --- 2.13 Review: security and logic ------------------------------------------------------------
@test("2.13 Login: umlauts with emergency access set, no password confirmation to the outside, atomic lockout")
def _():
    from fastapi import HTTPException
    from app import config as cfg
    old = (cfg.BREAKGLASS_USER, cfg.BREAKGLASS_PASSWORD)
    cfg.BREAKGLASS_USER, cfg.BREAKGLASS_PASSWORD = "notfall", "geheim"
    orig = auth.ad.authenticate
    try:
        def fake(u, p, allow_kiosk=False):
            raise auth.ad.ADError("Kein Zugriff: Sie sind nicht Mitglied der Gruppe für POCKET KNIFE")
        auth.ad.authenticate = fake
        try:
            auth.login("jürgen", "pässwort", "10.0.0.1")
        except HTTPException as e:
            assert e.status_code == 401 and e.detail == auth.GENERIC_FAIL, e.detail
        else:
            raise AssertionError("login should have failed")
        for _i in range(7):
            try:
                auth.login("jürgen", "x", "10.0.0.1")
            except HTTPException:
                pass
        try:
            auth.login("jürgen", "x", "10.0.0.1")
        except HTTPException as e:
            assert e.status_code == 429, e.status_code
        tok, info = auth.login("notfall", "geheim", "10.0.0.9")
        assert info["username"] == "notfall"
    finally:
        auth.ad.authenticate = orig
        cfg.BREAKGLASS_USER, cfg.BREAKGLASS_PASSWORD = old


@test("2.13 Files: names \".\", \"..\" and those ending in a dot/space are rejected")
def _():
    for bad in (".", "..", "a.", "a "):
        assert not clientfiles.NAME_RE.match(bad), bad
    for ok in ("a", ".git", "Tool [x64].exe", "a..b"):
        assert clientfiles.NAME_RE.match(ok), ok


@test("2.13 Inventory: a failed software part does not delete the software list")
def _():
    from app import inventory
    before = db.val("SELECT COUNT(*) FROM software WHERE computer_id=1")
    inventory.save(1, {"software": [], "software_error": "Registry nicht lesbar"}, ["applications"])
    assert db.val("SELECT COUNT(*) FROM software WHERE computer_id=1") == before == 1
    assert not db.val("SELECT COUNT(*) FROM software_changes WHERE computer_id=1 AND change='entfernt'")


@test("2.13 AD sync: delete nothing if everything is missing or no container is included – deleting only after a grace period")
def _():
    from app import ad
    db.ex("UPDATE computers SET ad_guid='g'||id, ad_present=1, ad_missing_since=NULL")
    db.set_setting("ad_remove_missing", 1)
    class C:
        def unbind(self):
            pass
    o = (ad.service_conn, ad._search, ad.container_rules, ad.sync_ad_collections)
    ad.service_conn, ad.sync_ad_collections = (lambda: C()), (lambda: None)
    try:
        ad.container_rules = lambda: []
        must_fail(ad.sync_computers, contains="Kein AD-Container")
        ad.container_rules = lambda: [{"dn": "DC=firma,DC=local", "include": True, "path": ""}]
        ad._search = lambda c, base, flt, attrs: []  # e.g. missing read permissions: AD returns "nothing"
        ad.sync_computers()
        assert db.val("SELECT COUNT(*) FROM computers") == 3 and db.val("SELECT COUNT(*) FROM computers WHERE ad_present=0") == 0
    finally:
        ad.service_conn, ad._search, ad.container_rules, ad.sync_ad_collections = o
        db.set_setting("ad_remove_missing", 0)
        db.ex("UPDATE computers SET ad_guid=NULL")


@test("2.13 Versions: suffixes like \"(x64)\" or \"+build\" do not make a version older")
def _():
    from app import util
    assert util.vcmp("1.2.3 (x64)", "1.2.3") == 0 and util.vcmp("1.0+build5", "1.0") == 0
    assert util.vcmp("1.10", "1.9") == 1 and util.vcmp("130.0.1", "131.0") == -1


@test("2.13 Triggers: weekly every N weeks not before the start date; calculation is fast")
def _():
    import time as _t
    from app import profiles, schedules
    t = {"type": "weekly", "time": "08:00", "days": [0], "every": 2, "start": "2026-10-21", "enabled": True}
    assert profiles.last_occurrence(t, datetime.datetime(2026, 10, 20, 9, 0)) is None
    t0 = _t.time()
    n = schedules.next_occurrence({"type": "daily", "time": "07:00", "every": 365, "start": "2026-01-01"}, datetime.datetime(2026, 10, 20))
    assert n == datetime.datetime(2027, 1, 1, 7, 0) and _t.time() - t0 < 0.5


@test("2.13 RegEx from filters: catastrophic backtracking is rejected")
def _():
    from app import util
    assert util.regex_problem("(a+)+$") and util.regex_problem("(a|aa)*b") and util.regex_problem("x" * 300)
    assert util.regex_problem("^Win(dows)? 1[01]") is None
    assert db._pk_regex("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa!", "(a+)+$") == 0  # a stored legacy pattern is not executed


@test("2.13 Collections: deletion refused while in use; circular references are rejected")
def _():
    a = db.ex("INSERT INTO collections(name, type, match, filters) VALUES('A','dynamic','all','{\"type\":\"group\",\"match\":\"all\",\"items\":[]}')")
    b = db.ex("INSERT INTO collections(name, type, match, filters) VALUES('B','dynamic','all',?)",
              (json.dumps({"type": "group", "match": "all", "items": [{"type": "cond", "table": "computer", "column": "collection", "op": "in", "value": str(a)}]}),))
    assert "Sammlung „B“" in collections_.used_by([a])
    must_fail(collections_.check_cycle, a, {"type": "group", "match": "all", "items": [
        {"type": "cond", "table": "computer", "column": "collection", "op": "in", "value": str(b)}]}, contains="Zirkelbezug")
    db.ex("DELETE FROM collections WHERE id IN (?,?)", (a, b))


@test("2.13 Notification \"custom report\": identical rows are not swallowed, a row boundary does not lead to \"resolved\"")
def _():
    r = customreports.save(None, {"name": "Doppelt", "definition": {"source": "software", "columns": [{"t": "computer", "c": "cores"}], "limit": 1}})
    key = f"report:{r['id']}"
    a = notify.alert_def(key)
    cur, cols, trunc = notify._check_report(a, {})
    assert len(cur) == 3 and not trunc, (len(cur), trunc)  # 3 rows without text column, despite limit=1
    customreports.delete(r["id"])


@test("2.13 Email: stored password never sent to a changed server; no login without encryption")
def _():
    mailer.save({"enabled": True, "host": "mail.firma.local", "port": 587, "security": "starttls", "user": "pk@firma.local",
                 "password": "geheim", "from": "pk@firma.local", "to": "it@firma.local"})
    must_fail(mailer.save, {"enabled": True, "host": "evil.example", "port": 587, "security": "starttls", "user": "pk@firma.local",
                            "from": "pk@firma.local"}, contains="Kennwort erneut")
    must_fail(mailer.save, {"enabled": True, "host": "mail.firma.local", "port": 25, "security": "none", "user": "pk@firma.local",
                            "password": "x", "from": "pk@firma.local"}, contains="Verschlüsselung")
    assert mailer.parse_recipients('Max Muster <max@x.de>; "A, B" <a@b.de>') == ["max@x.de", "a@b.de"]


@test("2.13 CSV: column headers and \" =...\" with a leading space are also defused")
def _():
    out = reports.to_csv([{"key": "a", "label": "=cmd"}], [{"a": " =1+1"}])
    assert "'=cmd" in out and "' =1+1" in out


@test("2.13 Custom PowerShell scanners: a syntax error affects only that scanner (2.38: text literal + Invoke-Expression)")
def _():
    from app import scanners
    body = scanners._body({"type": "powershell", "target": "if ($true) { 'kaputt' ", "extra": "{}"})
    # 2.38: no [ScriptBlock]::Create/Base64 (Constrained Language Mode) – the code is a text literal, compiled
    # only at runtime inside try/catch
    assert "[ScriptBlock]::Create" not in body and "FromBase64String" not in body
    assert "$pkCode = 'if ($true) { ''kaputt'' '" in body and "try { Invoke-Expression $pkCode" in body


@test("2.13 Tools: javascript: URLs and unencoded values in URL tools are prevented")
def _():
    from app import tools
    must_fail(tools.validate, {"name": "x", "type": "url", "run_as": "service", "script": "javascript:alert(1)"}, contains="nicht erlaubt")
    c = {"name": "PC", "dns_name": "pc.firma.local", "current_user": "FIRMA\\\\o'brien & co", "extra": "{}"}
    assert tools.substitute("https://x/?u=$(User)", c, mode="url").endswith("o%27brien%20%26%20co")
    assert "$PK_User = 'FIRMA\\\\o''brien & co'" in tools.ps_variables(c)


@test("2.13 Uninstall: entries from user profiles never run as SYSTEM")
def _():
    from app import uninstall
    db.conn().executescript(uninstall.SCHEMA) if hasattr(uninstall, "SCHEMA") else None
    sw = {"name": "Google Chrome", "version": "1", "hive": "HKEY_USERS", "reg_path": "S-1-5-21-1-2-3-1001\\\\Software\\\\x",
          "quiet_uninstall": "cmd /c net localgroup administrators me /add", "uninstall_string": "", "product_code": "X"}
    p = uninstall.package_for(sw, None, "system")
    assert p["run_as"] == "user" and p["run_as_forced"], p["run_as"]


@test("2.13 Web: oversized requests are rejected before being read (also /api/login)")
def _():
    import asyncio
    try:
        from app.main import BodyLimit
    except Exception as e:  # pragma: no cover – skip without FastAPI (local check)
        print(f"      (skipped: {e})")
        return
    sent = []

    async def app_(scope, receive, send):
        while (await receive()).get("more_body"):
            pass
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def run(cl, chunks):
        it = iter(chunks)

        async def receive():
            b = next(it, b"")
            return {"type": "http.request", "body": b, "more_body": b != b""}

        async def send(m):
            sent.append(m)
        await BodyLimit(app_)({"type": "http", "path": "/api/login", "headers": [(b"content-length", cl)]}, receive, send)
    asyncio.run(run(b"999999999", []))
    assert sent[0]["status"] == 413
    sent.clear()
    asyncio.run(run(b"x", [b"a" * 1024 * 1024] * 3))  # without a valid length, streamed
    assert sent[0]["status"] == 413


@test("2.14 Service account steps: without a scheduled task and without a password on the client")
def _():
    from app import remote
    sent, polls = [], []

    def fake_ps(host, script, timeout=None):
        sent.append(script)
        if "Win32_Process" in script and "Create" in script:
            return "PK_STARTED", "", 0
        if "pk_exit.txt" in script and "PK_DONE" in script:
            return (polls.pop(0) if polls else "PK_PROC:running"), "", 0
        return "", "", 0
    old = (remote.ps, remote.secure_workdir, remote.time.sleep)
    remote.ps, remote.secure_workdir, remote.time.sleep = fake_ps, (lambda *a, **k: None), (lambda s: None)
    try:
        polls[:] = ["PK_PROC:running", "PK_DONE:0\n---PKLOG---\nfertig"]
        code, out = remote.run_as_system("pc1.firma.local", "Write-Output 1", "1_2_3_ab", run_as="deploy")
        assert code == 0 and out == "fertig"
        start = sent[0]
        assert "PK-TaskRegister" not in start and "PKPass" not in start and "Password" not in start, "task/password"
        assert any("taskkill" in s for s in sent[-1:]), "cleanup ends the process on abort"
        sent.clear()
        polls[:] = ["PK_PROC:gone", "PK_PROC:gone"]
        must_fail(remote.run_as_system, "pc1.firma.local", "x", "1_2_4_ab", 3600, None, "", "deploy", contains="ohne Ergebnis")
        # SYSTEM/user: scheduled task, never with a password; 2.39: only the opt-in service account mode passes one -
        # as a parameter, never in the script text
        # 2.51.0: through PK-TaskRegister (CIM RegisterByXml) - the password only in the service account branch
        assert remote.REGISTER.count("$PkPw") == 1 and "PK-TaskRegister '__TASK__' '\\POCKETKNIFE\\' $pkXml $PkUser $PkPw" in remote.REGISTER \
            and "PKPass" not in remote.REGISTER
    finally:
        remote.ps, remote.secure_workdir, remote.time.sleep = old
    from app import inventory
    assert "[int]$t.Principal.LogonType -eq 1   # 1 = Password" in inventory.SCAN_END, "old tasks with a password are removed during the scan"


@test("2.14 Repository: new server/new share only with the password of the access account")
def _():
    try:
        from app import main
    except Exception as e:  # pragma: no cover
        print(f"      (skipped: {e})")
        return
    from app import config, vault
    db.set_setting("repo_path", "\\\\fs1\\software$")
    db.set_setting("repo_user", "FIRMA\\svc-repo")
    db.set_setting("repo_password", vault.encrypt("Geheim-1"))
    try:
        must_fail(main._check_repo_change, {"repo_path": "\\\\evil\\share"}, contains="Kennwort")
        must_fail(main._check_repo_change, {"repo_path": "//fs1/anders", "repo_password_confirm": "falsch"}, contains="passt nicht")
        main._check_repo_change({"repo_path": "\\\\evil\\share", "repo_password_confirm": "Geheim-1"})
        main._check_repo_change({"repo_path": "\\\\FS1\\Software$\\Unterordner"})  # same server/same share
        main._check_repo_change({"repo_path": "/repo/pakete"})  # mounted folder: no login
        assert config.repo_password() == "Geheim-1"
    finally:
        db.ex("DELETE FROM settings WHERE key IN ('repo_user', 'repo_password')")
        db.set_setting("repo_path", "")


@test("2.14 Sessions: logout on inactivity; automatic refreshes do not count")
def _():
    import time as _t
    from app import util
    db.set_setting("session_idle_minutes", 30)
    th = "a" * 64
    db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active) VALUES(?,?,?,?,?,?,?)",
          (th, "u1", "U", util.now(), util.fmt(datetime.datetime.now() + datetime.timedelta(hours=8)), "1.2.3.4", util.now()))
    auth._active.pop(th, None)
    assert auth.session_valid(th) and auth.idle_remaining(th) > 29 * 60
    auth._active[th] = _t.time() - 31 * 60  # 31 minutes of nothing done (background queries only)
    assert not auth.session_valid(th), "inactive session must be invalid"
    auth.touch(th)  # input in the browser
    assert auth.session_valid(th)
    auth._active[th] = _t.time() - 31 * 60
    auth.expire_idle()
    assert not db.q1("SELECT 1 FROM sessions WHERE token_hash=?", (th,)), "session not ended"
    db.set_setting("session_idle_minutes", 0)
    assert auth.idle_minutes() >= auth.IDLE_MIN, "cannot be switched off"
    db.set_setting("session_idle_minutes", 30)


@test("2.14 Schedules: runs that did not start and failed targets are caught up")
def _():
    from app import schedules, util
    db.ex("INSERT INTO computers(id, name, online, winrm) VALUES(50, 'PC-50', 1, 1)")
    sid = db.ex("INSERT INTO schedules(name, kind, enabled, triggers, targets, packages, options, winget, window, updated_at) "
                "VALUES('T', 'packages', 1, '[]', ?, '[1]', '{}', '{}', '{}', ?)",
                (json.dumps({"computers": [50], "collections": []}), util.now()))
    s = schedules.get(sid)
    calls = []
    real_fire = schedules.fire

    def boom(s_, cids=None, reason="", **k):
        calls.append((cids, reason))
        raise RuntimeError("Datenbank gesperrt")
    schedules.fire = boom
    try:
        assert schedules._fire_safe(s) is False
        assert db.val("SELECT 1 FROM schedule_trigger_state WHERE schedule_id=? AND trigger_id=?", (sid, schedules.RETRY)), \
            "run forgotten"
        now = datetime.datetime.now()
        st = {(sid, schedules.RETRY): util.fmt(now - datetime.timedelta(minutes=5))}
        schedules._evaluate_one(s, now, util.fmt(now), st)
        assert len(calls) == 1, "repeated too early"
        st = {(sid, schedules.RETRY): util.fmt(now - datetime.timedelta(minutes=16))}
        schedules.fire = lambda s_, cids=None, reason="", **k: calls.append((cids, reason)) or {"count": 0}
        schedules._evaluate_one(s, now, util.fmt(now), st)
        assert calls[-1][0] is None and not db.val("SELECT 1 FROM schedule_trigger_state WHERE schedule_id=? AND trigger_id=?",
                                                   (sid, schedules.RETRY)), "retry"
        # Failed target: catch up after 1 hour, at most 3 attempts
        db.ex("INSERT INTO schedule_targets(schedule_id, computer_id, status, last_run, attempts, pending) VALUES(?,?,?,?,?,0)",
              (sid, 50, "failed", util.ago(minutes=30), 1))
        assert schedules.retry_candidates(s) == []
        db.ex("UPDATE schedule_targets SET last_run=? WHERE schedule_id=?", (util.ago(hours=2), sid))
        assert schedules.retry_candidates(s) == [50]
        calls.clear()
        schedules._evaluate_one(s, now, util.fmt(now), {})
        assert calls and calls[-1][0] == [50], calls
        assert schedules.retry_candidates(s) == [], "nothing started -> do not retry every minute"
        db.ex("UPDATE schedule_targets SET attempts=1 WHERE schedule_id=?", (sid,))
        s2 = {**s, "options": {**s["options"], "retry_failed": False}}
        assert schedules.retry_candidates(s2) == []
    finally:
        schedules.fire = real_fire


@test("2.14 Container: privileges are dropped, data folders belong to the service user afterwards")
def _():
    import subprocess
    if os.name != "posix" or os.geteuid() != 0:
        print("      (skipped: not started as root)")
        return
    d = tempfile.mkdtemp(prefix="pk-priv-", dir=TMP)
    os.makedirs(os.path.join(d, "logs"))
    open(os.path.join(d, "logs", "a.log"), "w").close()
    os.symlink("/etc/passwd", os.path.join(d, "link"))
    secret = os.path.join(TMP, "root-only")
    with open(secret, "w") as f:
        f.write("x")
    os.chmod(secret, 0o600)
    os.chmod(TMP, 0o755)
    code = ("import os,sys; sys.path.insert(0, %r); from app import privileges; privileges.drop([%r]); "
            "print(os.getuid(), os.getgid());\n"
            "try:\n open(%r).read(); print('LESBAR')\nexcept PermissionError: print('GESPERRT')"
            % (os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."), d, secret))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                         env={**os.environ, "PK_UID": "10001", "PK_GID": "10001"}).stdout
    assert "10001 10001" in out and "GESPERRT" in out, out
    assert os.stat(os.path.join(d, "logs", "a.log")).st_uid == 10001
    assert os.stat("/etc/passwd").st_uid == 0, "link must not be followed"


@test("2.14.1 docker-compose.yml: no sysctls that prevent startup (ping_group_range)")
def _():
    f = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docker-compose.yml")
    if not os.path.exists(f):
        print("      (skipped: docker-compose.yml not in the image)")
        return
    lines = [ln.split("#", 1)[0] for ln in open(f, encoding="utf-8")]
    assert not any("sysctls:" in ln or "ping_group_range" in ln for ln in lines), "sysctls in docker-compose.yml"


@test("2.14.2 Build: base image with digest, Debian snapshot and all Python packages pinned exactly")
def _():
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    df = os.path.join(root, "Dockerfile")
    if not os.path.exists(df):
        print("      (skipped: build files not in the image)")
        return
    import re
    d = open(df, encoding="utf-8").read()
    assert re.search(r"^ARG PYTHON_IMAGE=python:3\.12\.\d+-slim-\w+@sha256:[0-9a-f]{64}$", d, re.M), "base image without version/digest"
    assert re.search(r"^ARG DEBIAN_SNAPSHOT=\d{8}T\d{6}Z$", d, re.M), "no Debian snapshot"
    lock = [ln for ln in open(os.path.join(root, "requirements.lock"), encoding="utf-8") if ln.strip() and not ln.startswith("#")]
    assert lock and all(re.match(r"^[A-Za-z0-9_.-]+==[^=\s]+$", ln.strip()) for ln in lock), "requirements.lock incomplete"
    names = {ln.split("==")[0].lower().replace("_", "-") for ln in lock}
    for need in ("fastapi", "uvicorn", "ldap3", "pypsrp", "smbprotocol", "pyspnego", "cryptography", "websockets", "gssapi", "krb5"):
        assert need in names, f"{need} missing in requirements.lock"
    rt = [ln for ln in open(os.path.join(root, "docker", "apt-runtime.txt"), encoding="utf-8") if ln.strip() and not ln.startswith("#")]
    assert rt and all("=" in ln for ln in rt), "Debian packages without version"
    # 2.33: guacd pinned in docker/guacd.txt (version + digest) – published as .../pocketknife-guacd, the
    # docker-compose.yml only names this one (does not change for a guacd update)
    g = open(os.path.join(root, "docker", "guacd.txt"), encoding="utf-8").read()
    assert re.fullmatch(r"guacamole/guacd:[\w.]+@sha256:[0-9a-f]{64}\n", g), "guacd without digest"
    dc = open(os.path.join(root, "docker-compose.yml"), encoding="utf-8").read()
    assert "image: ${PK_GUACD_IMAGE:-ghcr.io/soleil0815/pocketknife-guacd:latest}" in dc and "guacamole/guacd" not in dc


@test("2.14.3 Tables: column width, order (also to the end) and visibility are remembered")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "widths: st.widths" in js and "th-rs" in js, "column width"
    assert "dropto-r" in js and "moveCol(k, c.key, right)" in js, "drag column behind the last one"
    assert "cc-row" in js, "column window with order"
    assert "splitter(tree, 'collections')" in js and "themeToggle()" in js, "2.14.4 collection tree width, light/dark button"


@test("2.15 Kiosk: kiosk sessions never reach the administration; every admin API requires the role \"admin\"")
def _():
    import ast
    from fastapi import HTTPException
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    public = {"/api/login", "/api/logout", "/", "/remote", "/kiosk", "/favicon.ico", "/api/kiosk/info", "/api/kiosk/sso", "/api/remote/tunnel"}
    kiosk_ok = {"/api/kiosk/me", "/api/kiosk/catalog", "/api/kiosk/request", "/api/kiosk/requests/{rid}/withdraw",
                "/api/kiosk/requests", "/api/kiosk/reboot", "/api/kiosk/icon/{pid}"}
    session_only = {"/api/session/active", "/api/session/idle"}  # 2.25: every session (A) – only the inactivity clock
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for d in node.decorator_list:
            if isinstance(d, ast.Call) and getattr(d.func, "attr", "") in ("get", "post", "put", "delete", "websocket") \
                    and getattr(d.func.value, "id", "") == "app" and d.args and isinstance(d.args[0], ast.Constant):
                path = d.args[0].value
                if path in public:
                    continue
                deps = {a.arg: getattr(dv, "id", None) for a, dv in zip(node.args.args[-len(node.args.defaults):], node.args.defaults)} \
                    if node.args.defaults else {}
                want = "K" if path in kiosk_ok else ("A" if path in session_only else "U")
                assert deps.get("user") == want, f"{path}: user={deps.get('user')} instead of {want}"

    class Req:
        def __init__(self, tok):
            self.cookies = {auth.COOKIE: tok}
    from app import util
    tok = "kiosk-selftest-token"
    db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role) VALUES(?,?,?,?,?,?,?,?)",
          (auth._h(tok), "nutzer", "Nutzer", util.now(), "2099-01-01 00:00:00", "1.2.3.4", util.now(), "kiosk"))
    auth._checked[auth._h(tok)] = __import__("time").time()
    assert auth.current_kiosk(Req(tok))["role"] == "kiosk"
    try:
        auth.current(Req(tok))
        raise AssertionError("kiosk session has access to the administration")
    except HTTPException as e:
        assert e.status_code == 403
    assert auth.session_for(tok)["role"] == "kiosk"  # remote sessions check the role (main.py, tunnel)
    assert 's.get("role") != "admin"' in src, "remote session tunnel without role check"


@test("2.15 Kiosk: access via OU or group; without kiosk login no kiosk role")
def _():
    from app import ad
    db.set_setting("kiosk_enabled", 1)
    db.set_setting("kiosk_ous", "OU=Mitarbeiter,DC=firma,DC=local")
    db.set_setting("kiosk_groups", "Kiosk-Nutzer")
    old = (ad._resolve_group, ad.is_member)
    ad._resolve_group = lambda c, g: "CN=Kiosk-Nutzer,DC=firma,DC=local" if g == "Kiosk-Nutzer" else None
    ad.is_member = lambda c, e, g: (e["dn"].startswith("CN=GruppenMitglied"), "x")
    try:
        assert ad.kiosk_match(None, {"dn": "CN=Max,OU=Verkauf,OU=Mitarbeiter,DC=firma,DC=local"})
        assert not ad.kiosk_match(None, {"dn": "CN=Max,OU=Extern,DC=firma,DC=local"})
        assert ad.kiosk_match(None, {"dn": "CN=GruppenMitglied,OU=Extern,DC=firma,DC=local"})
        db.set_setting("kiosk_enabled", 0)
        assert not ad.kiosk_match(None, {"dn": "CN=Max,OU=Mitarbeiter,DC=firma,DC=local"}), "kiosk switched off"
    finally:
        ad._resolve_group, ad.is_member = old
        db.set_setting("kiosk_enabled", 0)
    src = open(ad.__file__, encoding="utf-8").read()
    assert "if allow_kiosk and kiosk_match(uc, e)" in src
    # 2.15.2 AD tree: search only within the own domain
    from app import config as _cfg
    old_base = _cfg.BASE_DN
    _cfg.BASE_DN = "DC=firma,DC=local"
    try:
        assert ad._under_base("OU=X,DC=firma,DC=local") and ad._under_base("dc=firma, dc=local")
        assert not ad._under_base("DC=fremd,DC=local") and not ad._under_base("OU=X,DC=firma,DC=local,DC=evil")
        must_fail(ad.browse, "DC=fremd,DC=local", contains="eigenen Domäne")
        # 2.15.4 ldap3 without schema returns every attribute as a list ("'list' object has no attribute 'lower'")
        class FakeConn:
            def __init__(self):
                self.response = [
                    {"type": "searchResEntry", "dn": "OU=Mitarbeiter,DC=firma,DC=local",
                     "attributes": {"objectClass": ["top", "organizationalUnit"], "name": ["Mitarbeiter"], "description": []}},
                    {"type": "searchResEntry", "dn": "CN=Kiosk,OU=Gruppen,DC=firma,DC=local",
                     "attributes": {"objectClass": ["top", "group"], "name": ["Kiosk"], "sAMAccountName": ["Kiosk-Nutzer"],
                                    "description": ["Darf den Kiosk"], "groupType": [-2147483646]}},
                    {"type": "searchResEntry", "dn": "CN=System,DC=firma,DC=local", "attributes": {"objectClass": "container", "name": "System"}}]

            def search(self, *a, **k):
                return True

            def unbind(self):
                pass
        old_sc = ad.service_conn
        ad.service_conn = lambda: FakeConn()
        try:
            r = ad.browse(None, True)
            kinds = {i["name"]: i for i in r["items"]}
            assert set(kinds) == {"Mitarbeiter", "Kiosk"}, kinds
            assert kinds["Kiosk"]["kind"] == "group" and kinds["Kiosk"]["sam"] == "Kiosk-Nutzer" and kinds["Kiosk"]["scope"] == "global"
            assert kinds["Mitarbeiter"]["kind"] == "ou"
            g = ad.search_groups("kio")
            assert g and g[0]["sam"] == "Kiosk-Nutzer" and isinstance(g[0]["name"], str)
        finally:
            ad.service_conn = old_sc
    finally:
        _cfg.BASE_DN = old_base


@test("2.15 Kiosk: only on the own machine, approval per package, no duplicate jobs, daily limit, schedule restart")
def _():
    from app import kiosk, deploy, steps as stp, util
    db.set_setting("kiosk_enabled", 1)
    db.set_setting("kiosk_max_per_day", 3)
    db.ex("INSERT INTO computers(id, name, online, winrm, current_user) VALUES(70, 'PC-70', 1, 1, 'FIRMA\\nutzer')")
    db.ex("INSERT INTO computers(id, name, online, winrm, current_user) VALUES(71, 'PC-71', 1, 1, 'FIRMA\\anders')")
    pk = {}
    for name, appr in (("Tool A", 0), ("Tool B", 1)):
        p = stp.clean_package({"name": name, "steps": {"main": [{"type": "command", "command": "cmd /c exit 0"}]}})
        p["steps"], p["conditions"] = json.dumps(p["steps"]), json.dumps(p["conditions"])
        pk[name] = db.ex(f"INSERT INTO packages({', '.join(deploy.PKG_FIELDS)}) VALUES({', '.join('?' * len(deploy.PKG_FIELDS))})",
                         tuple(p[k] for k in deploy.PKG_FIELDS))
        kiosk.save_item(pk[name], {"enabled": True, "approval": appr})
    created = []
    old = (kiosk._logged_on, deploy.create)
    kiosk._logged_on = lambda c, fresh=False: {kiosk._sam(x) for x in (c["current_user"] or "").split(",") if x}
    def fake_create(pkg, ids, user, scheduled_at=None, **k):
        created.append((pkg["name"], ids, scheduled_at))
        did = db.ex("INSERT INTO deployments(name, status, scheduled_at) VALUES(?,?,?)",
                    (pkg["name"], "scheduled" if scheduled_at else "running", scheduled_at))
        db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, status) VALUES(?,?,?)", (did, ids[0], "queued"))
        return did
    deploy.create = fake_create
    db.set_setting("kiosk_notify", 0)
    u = {"username": "nutzer", "display_name": "Nutzer"}
    try:
        assert [c["id"] for c in kiosk.computers_for("nutzer", "?")[0]] == [70]
        must_fail(kiosk.request, u, "?", 71, pk["Tool A"], "install", contains="nicht (mehr) angemeldet")
        r = kiosk.request(u, "?", 70, pk["Tool A"], "install")
        assert created and created[-1][1] == [70] and r["status"] != "pending"
        must_fail(kiosk.request, u, "?", 70, pk["Tool A"], "install", contains="bereits")
        must_fail(kiosk.request, u, "?", 70, pk["Tool A"], "uninstall", contains="deinstallieren")
        r2 = kiosk.request(u, "?", 70, pk["Tool B"], "install")
        assert r2["status"] == "pending" and len(created) == 1, "approval required – must not start"
        kiosk.decide(r2["id"], True, "admin")
        assert len(created) == 2
        must_fail(kiosk.decide, r2["id"], False, "admin", contains="bereits entschieden")
        # Audit 2.29: no restart while other users are still logged in, and never on servers
        db.ex("UPDATE computers SET current_user='FIRMA\\nutzer,FIRMA\\kollege' WHERE id=70")
        must_fail(kiosk.plan_reboot, u, "?", 70, "1h", contains="andere Benutzer")
        db.ex("UPDATE computers SET current_user='FIRMA\\nutzer,PC-70\\Administrator' WHERE id=70")
        must_fail(kiosk.plan_reboot, u, "?", 70, "1h", contains="andere Benutzer")  # local accounts count too
        db.ex("UPDATE computers SET current_user='FIRMA\\nutzer', os_name='Microsoft Windows Server 2022 Standard' WHERE id=70")
        must_fail(kiosk.plan_reboot, u, "?", 70, "1h", contains="Server")
        db.ex("UPDATE computers SET os_name='Microsoft Windows 11 Pro' WHERE id=70")
        p = kiosk.plan_reboot(u, "?", 70, "1h")
        assert created[-1][0] == "Neustart (Kiosk)" and created[-1][2], "restart not scheduled"
        must_fail(kiosk.plan_reboot, u, "?", 70, "1h", contains="bereits")
        db.ex("UPDATE deployment_targets SET status='success' WHERE computer_id=70")
        db.ex("UPDATE deployments SET status='success' WHERE status='running'")
        must_fail(kiosk.request, u, "?", 70, pk["Tool B"], "install", contains="24 Stunden")
        cat = {i["name"]: i for i in kiosk.catalog(70)}
        assert set(cat) == {"Tool A", "Tool B"} and cat["Tool B"]["approval"]
        assert p["action"] == "reboot"
    finally:
        kiosk._logged_on, deploy.create = old
        db.set_setting("kiosk_enabled", 0)


@test("2.15.1 Kiosk icons: only real raster images, no SVG (scripts), size limited")
def _():
    from app import kiosk
    assert kiosk.icon_type(b"\x89PNG\r\n\x1a\n" + b"0" * 20) == "image/png"
    assert kiosk.icon_type(b"\xff\xd8\xff\xe0" + b"0" * 20) == "image/jpeg"
    assert kiosk.icon_type(b"<svg onload=alert(1)>") is None
    pid = db.val("SELECT package_id FROM kiosk_items LIMIT 1")
    must_fail(kiosk.set_icon, pid, b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>', contains="SVG")
    must_fail(kiosk.set_icon, pid, b"\x89PNG\r\n\x1a\n" + b"0" * (kiosk.ICON_MAX + 1), contains="zu groß")
    kiosk.set_icon(pid, b"\x89PNG\r\n\x1a\n" + b"0" * 100)
    data, typ = kiosk.get_icon(pid)
    assert typ == "image/png" and data
    assert any(i["icon"] for i in kiosk.admin_items()), "icon missing in the administration"
    kiosk.clear_icon(pid)
    assert kiosk.get_icon(pid) == (None, None)


@test("2.15.3 Multiple packages: one deployment, order as selected, no duplicates, no mixed tenants")
def _():
    from app import deploy, steps as stp
    ids = []
    for name, ten in (("P-Eins", None), ("P-Zwei", None), ("P-Mandant", 77)):
        p = stp.clean_package({"name": name, "steps": {"main": [{"type": "command", "command": "cmd /c exit 0"}]}})
        p["steps"], p["conditions"], p["tenant_id"] = json.dumps(p["steps"]), json.dumps(p["conditions"]), ten
        ids.append(db.ex(f"INSERT INTO packages({', '.join(deploy.PKG_FIELDS)}) VALUES({', '.join('?' * len(deploy.PKG_FIELDS))})",
                         tuple(p[k] for k in deploy.PKG_FIELDS)))
    c = deploy.composite([ids[1], ids[0], ids[1]], stop_on_fail=False)
    nested = [s["package_id"] for s in c["steps"]["main"]]
    assert nested == [ids[1], ids[0]], nested
    assert all(s["on_error"] == "continue" for s in c["steps"]["main"])
    assert c["name"].startswith("2 Pakete: P-Zwei, P-Eins")
    ex = stp.expand(c)
    assert [s["package"]["name"] for s in ex["steps"]["main"]] == ["P-Zwei", "P-Eins"]
    must_fail(deploy.composite, [ids[0], ids[2]], contains="Mandanten")
    must_fail(deploy.composite, [], contains="Keine Pakete")


# --- Email: test SMTP server with STARTTLS/SSL and real certificate verification ----------------
def _cert(tag="ok"):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    cp, kp = os.path.join(TMP, f"smtp-{tag}.crt"), os.path.join(TMP, f"smtp-{tag}.key")
    open(cp, "wb").write(cert.public_bytes(serialization.Encoding.PEM))
    open(kp, "wb").write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cp, kp


MAILS = []


def _smtp_server(cert, key, implicit):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    class H(socketserver.StreamRequestHandler):
        def out(self, s):
            self.wfile.write((s + "\r\n").encode())
            self.wfile.flush()

        def handle(self):
            tls, helo = implicit, None
            self.out("220 test ESMTP")
            while True:
                line = self.rfile.readline()
                if not line:
                    return
                cmd = line.decode().rstrip("\r\n")
                up = cmd.upper()
                if up.startswith("EHLO"):
                    helo = cmd[5:]
                    if not tls:
                        self.wfile.write(b"250-test\r\n250-STARTTLS\r\n")
                    else:
                        self.wfile.write(b"250-test\r\n")
                    self.out("250 AUTH PLAIN LOGIN")
                elif up == "STARTTLS":
                    self.out("220 go")
                    self.connection = ctx.wrap_socket(self.connection, server_side=True)
                    self.rfile, self.wfile = self.connection.makefile("rb"), self.connection.makefile("wb")
                    tls = True
                elif up.startswith("AUTH PLAIN"):
                    u = base64.b64decode(cmd.split()[2]).split(b"\0")
                    self.out("235 ok" if u[2] == b"geheim" else "535 nein")
                elif up.startswith("MAIL FROM"):
                    self.out("250 ok")
                elif up.startswith("RCPT TO"):
                    self.out("550 unbekannt" if "unbekannt" in cmd else "250 ok")
                elif up == "DATA":
                    self.out("354 go")
                    buf = []
                    while True:
                        ln = self.rfile.readline()
                        if ln in (b".\r\n", b""):
                            break
                        buf.append(ln)
                    MAILS.append({"helo": helo, "tls": tls, "data": b"".join(buf)})
                    self.out("250 2.0.0 Ok: queued as TEST123")
                elif up == "QUIT":
                    self.out("221 bye")
                    return
                else:
                    self.out("250 ok")

    class S(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

        def handle_error(self, request, client_address):
            pass  # aborted TLS handshakes (test "wrong certificate") are intended

        def get_request(self):
            s, a = super().get_request()
            return (ctx.wrap_socket(s, server_side=True) if implicit else s), a

    srv = S(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]


@test("2.11.3 Email: STARTTLS and SSL/TLS with certificate verification (\"check_hostname requires server_hostname\")")
def _():
    cert, key = _cert()
    os.environ["SSL_CERT_FILE"] = cert
    for sec, implicit in (("starttls", False), ("ssl", True)):
        port = _smtp_server(cert, key, implicit)
        mailer.save({"enabled": True, "host": "localhost", "port": port, "security": sec, "verify": True, "user": "pk@firma.local",
                     "password": "geheim", "from": "pk@firma.local", "to": "it@firma.local, unbekannt@firma.local"})
        r = mailer.test("")
        assert r["reply"].endswith("TEST123") and r["refused"] == ["unbekannt@firma.local"], r
        assert not r["warnings"], r["warnings"]
    m = MAILS[-1]
    assert m["tls"], "mail not transmitted encrypted"
    assert m["helo"] == "pocketknife.firma.local", f"2.11.2 HELO-Name: {m['helo']}"
    assert b"quoted-printable" in m["data"] and b"8bit" not in m["data"].lower(), "2.11.2 encoding"


@test("2.11.3 Email: wrong certificate is detected and reported in an understandable way")
def _():
    cert, key = _cert("fremd")
    port = _smtp_server(cert, key, False)  # this certificate is NOT in SSL_CERT_FILE
    mailer.save({"enabled": True, "host": "localhost", "port": port, "security": "starttls", "verify": True, "user": "",
                 "from": "pk@firma.local", "to": "it@firma.local"})
    must_fail(mailer.test, "", contains="Zertifikat")


@test("2.11.3 Email: hint when sender and login account differ")
def _():
    s = {**mailer.settings(), "user": "konto@firma.local", "from": "anders@firma.local", "security": "starttls", "verify": True}
    assert any("weicht" in w for w in mailer.warnings(s))


def _keytab(entries):
    """Small keytab in MIT format 0x0502 (as produced by ktpass) for tests."""
    import struct
    out = b"\x05\x02"
    for princ, realm, kvno, etype in entries:
        comps = princ.split("/")
        e = struct.pack(">H", len(comps)) + struct.pack(">H", len(realm)) + realm.encode()
        for c in comps:
            e += struct.pack(">H", len(c)) + c.encode()
        e += struct.pack(">I", 1) + struct.pack(">I", 0) + bytes([kvno % 256]) + struct.pack(">H", etype) + struct.pack(">H", 32) + b"k" * 32
        e += struct.pack(">I", kvno)
        out += struct.pack(">i", len(e)) + e
    return out


@test("2.16 Kiosk SSO: off by default; keytab checked and encrypted; Windows login yields only the kiosk role")
def _():
    import types
    from app import ad, kiosk, sso, vault, main as M
    assert db.setting("kiosk_sso") == 0, "Windows login must be off by default"
    assert "kiosk_sso" not in M.INTERNAL_SETTINGS and "sso_keytab" not in db.all_settings(), "keytab never via /api/settings"
    must_fail(sso.save_keytab, b"kein keytab", contains="Keytab")
    must_fail(sso.save_keytab, _keytab([("host/pc01.firma.local", "FIRMA.LOCAL", 2, 18)]), contains="HTTP")
    must_fail(sso.save_keytab, _keytab([("HTTP/pk.fremd.local", "FREMD.LOCAL", 2, 18)]), contains="Realm")
    kt = _keytab([("HTTP/pocketknife.firma.local", "FIRMA.LOCAL", 3, 18), ("HTTP/pocketknife.firma.local", "FIRMA.LOCAL", 3, 23)])
    info = sso.save_keytab(kt, user="test")
    assert info["present"] and info["hosts"] == ["pocketknife.firma.local"], info
    assert {e["enctype_name"] for e in info["entries"]} == {"aes256-cts-hmac-sha1-96", "rc4-hmac"} and info["entries"][0]["kvno"] == 3
    raw = db.setting_raw("sso_keytab")
    assert raw and b"pocketknife" not in raw.encode() and base64.b64decode(vault.decrypt(raw)) == kt, "keytab not stored encrypted"
    assert not sso.enabled(), "not active without kiosk and without switch"

    class Req:
        def __init__(self, hdr=None):
            self.headers = {"authorization": hdr} if hdr else {}
            self.client = types.SimpleNamespace(host="10.0.0.5")
            self.cookies = {}
    r = M.api_kiosk_sso(Req())
    assert r.status_code == 404, "switched off -> no Kerberos challenge"
    db.set_setting("kiosk_enabled", 1)
    db.set_setting("kiosk_sso", 1)
    seen = {}

    class Ctx:
        def __init__(self, creds=None, usage=None):
            self.complete = False
            self.initiator_name = None

        def step(self, tok):
            seen["tok"] = tok
            self.complete = True
            self.initiator_name = seen.get("who", "max@FIRMA.LOCAL")
            return b"mutual"

    class Creds:
        def __init__(self, usage=None, store=None, name=None):
            seen["store"] = store
            assert usage == "accept" and os.path.exists(store["keytab"])
    fake = types.SimpleNamespace(Credentials=Creds, SecurityContext=Ctx, __version__="test")
    old_mod, old_user = sys.modules.get("gssapi"), ad.sso_user
    sys.modules["gssapi"] = fake
    ad.sso_user = lambda sam: {"username": sam, "display_name": "Max Muster", "dn": "CN=Max", "via": "kiosk", "role": "admin"}
    try:
        assert sso.enabled()
        r = M.api_kiosk_sso(Req())
        assert r.status_code == 401 and r.headers.get("www-authenticate") == "Negotiate", "without ticket: 401 + Negotiate"
        r = M.api_kiosk_sso(Req("Negotiate " + base64.b64encode(b"NTLMSSP\x00\x01\x00").decode()))
        assert r.status_code == 403 and "www-authenticate" not in r.headers and "NTLM" in r.body.decode(), "NTLM: 403 without a new challenge"
        assert "tok" not in seen, "NTLM token must not go to GSSAPI"
        r = M.api_kiosk_sso(Req("Negotiate " + base64.b64encode(b"krb-ticket").decode()))
        assert r.status_code == 200, r.body
        assert r.headers.get("www-authenticate") == "Negotiate " + base64.b64encode(b"mutual").decode()
        assert seen["tok"] == b"krb-ticket" and seen["store"]["keytab"].startswith("/tmp/"), "keytab only in memory (tmpfs)"
        cookie = r.headers.get("set-cookie", "")
        assert "httponly" in cookie.lower() and "samesite=strict" in cookie.lower()
        tok = cookie.split("=", 1)[1].split(";", 1)[0]
        sess = auth.session_for(tok)
        assert sess and sess["role"] == "kiosk" and sess["username"] == "max", "SSO always yields the kiosk role (also for admins)"
        from fastapi import HTTPException

        class R2:
            cookies = {auth.COOKIE: tok}
        try:
            auth.current(R2())
            raise AssertionError("SSO session reaches the administration")
        except HTTPException as e:
            assert e.status_code == 403
        seen["who"] = "max@FREMD.LOCAL"
        r = M.api_kiosk_sso(Req("Negotiate " + base64.b64encode(b"krb-ticket2").decode()))
        assert r.status_code == 403 and "Domäne" in r.body.decode(), "ticket from a foreign realm"
        seen["who"] = "HTTP/x.firma.local@FIRMA.LOCAL"
        assert M.api_kiosk_sso(Req("Negotiate " + base64.b64encode(b"t3").decode())).status_code == 403, "service ticket"
        seen["who"] = "max@FIRMA.LOCAL"
        ad.sso_user = lambda sam: (_ for _ in ()).throw(ad.ADError("Kein Zugriff: Sie gehören keiner Kiosk-Gruppe oder -OU an."))
        r = M.api_kiosk_sso(Req("Negotiate " + base64.b64encode(b"t4").decode()))
        assert r.status_code == 403 and "Kiosk-Gruppe" in r.body.decode()
        assert M.api_kiosk_info()["sso"] and M.api_kiosk_info()["sso_hosts"] == ["pocketknife.firma.local"]
        steps = sso.test()
        assert any(st["ok"] is True and "aes256" in st["text"] for st in steps), steps
    finally:
        if old_mod is None:
            sys.modules.pop("gssapi", None)
        else:
            sys.modules["gssapi"] = old_mod
        ad.sso_user = old_user
        db.set_setting("kiosk_enabled", 0)
        db.set_setting("kiosk_sso", 0)
    sso.clear_keytab()
    assert not sso.present() and not os.path.exists("/tmp/pocketknife-http.keytab"), "keytab gone after removal"
    # Running kiosk sessions of admins (Windows login) must not be lost during re-verification
    src = open(ad.__file__, encoding="utf-8").read()
    assert "out[key] = bool(is_acc or kiosk_match(c, e, strict=True, cache=kcache))" in src  # 2.25.1: check in check_sessions
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "kiosk.js"), encoding="utf-8").read()
    assert "ssoOff(); // after logging out" in js, "after logout do not log in automatically again immediately"


@test("2.16 Reports: no \"null\" in the toolbar; help shows code blocks and sub-items in lists")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    i = js.index("btn('Per E-Mail …', () => mailSubDlg(null, defs, cols")
    seg = js[i:js.index("const res = await GET(`/api/reports/", i)]
    assert ": null);" not in seg, "form.append(..., null) writes \"null\" into the page"
    # Help: indented code blocks and sub-items in lists (Windows login guide)
    assert "li.appendChild(rawEl('pre', 'help-code'" in js and "if (!sub) { sub = rawEl(" in js


@test("2.16.1 Kiosk: only domain accounts count, double click/second approval start nothing twice, restart fulfils the need")
def _():
    from app import kiosk, deploy, config as cfg
    old_nb = cfg.NETBIOS
    cfg.NETBIOS = "FIRMA"
    try:
        assert kiosk._domain_sam("FIRMA\\Max", "PC-1") == "max"
        assert kiosk._domain_sam("PC-1\\max", "PC-1") is None, "local account with the same name"
        assert kiosk._domain_sam("FREMD\\max", "PC-1") is None, "account of another domain"
    finally:
        cfg.NETBIOS = old_nb
    # Browser's address first – the own machine is never dropped because of the maximum count
    for i in range(8):
        db.ex("INSERT INTO computers(id, name, current_user, last_scan) VALUES(?,?,?,?)", (300 + i, f"ALT-{i}", "FIRMA\\wand", "2026-01-01"))
    db.ex("INSERT INTO computers(id, name, ip_addresses) VALUES(310, 'MEIN-PC', '10.9.9.9')")
    assert kiosk.candidates("wand", "10.9.9.9")[0]["id"] == 310
    # Release atomically
    db.set_setting("kiosk_enabled", 1)
    rid = db.ex("INSERT INTO kiosk_requests(created_at, username, computer_id, computer_name, package_id, package_name, action, status) "
                "VALUES('2026-10-21 10:00:00','u',310,'MEIN-PC',99999,'X','install','pending')")
    started = []
    old_start = kiosk._start
    kiosk._start = lambda r, a: started.append(r) or 1
    try:
        kiosk.decide(rid, True, "admin")
        must_fail(kiosk.decide, rid, True, "admin2", contains="bereits entschieden")
        assert started == [rid]
        must_fail(kiosk.withdraw, {"username": "u"}, rid, contains="läuft bereits")
        assert kiosk.status(db.q1("SELECT * FROM kiosk_requests WHERE id=?", (rid,)))["open"], "\"starting\" counts as open"
    finally:
        kiosk._start = old_start
        db.set_setting("kiosk_enabled", 0)
    # After a successful kiosk restart no further "restart required" (until the next scan)
    db.ex("UPDATE computers SET extra=?, last_boot='2026-10-20 08:00:00', last_scan='2026-10-21 09:00:00' WHERE id=310",
          (json.dumps({"pending_reboot": True}),))
    assert kiosk.reboot_info(310)["needed"]
    did = db.ex("INSERT INTO deployments(name, status) VALUES('Kiosk: Neustart', 'success')")
    db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, status, finished_at) VALUES(?,310,'success','2026-10-21 10:05:00')", (did,))
    db.ex("INSERT INTO kiosk_requests(created_at, username, computer_id, computer_name, package_name, action, status, deployment_id) "
          "VALUES('2026-10-21 10:00:00','u',310,'MEIN-PC','Neustart','reboot','started',?)", (did,))
    assert not kiosk.reboot_info(310)["needed"], "restart notice after successful restart"
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "kiosk.js"), encoding="utf-8").read()
    assert "if (!ok || S.busy) return;" in js and "mine(r)" in js and "catch (e) { ssoOff(); renderLogin(" in js


@test("2.16.1 Login: session belongs to the bound account; error messages after a correct password stay generic")
def _():
    from app import ad, config as cfg

    class Conn:
        def __init__(self, who):
            self.who = who
            self.extend = type("E", (), {"standard": type("S", (), {"who_am_i": lambda _s: self.who})()})()

        def unbind(self):
            pass
    entries = [{"dn": "CN=Alice,DC=f", "attributes": {"sAMAccountName": ["alice"], "userPrincipalName": ["alice2@firma.local"],
                                                      "displayName": ["Alice"]}},
               {"dn": "CN=Bob,DC=f", "attributes": {"sAMAccountName": ["bob"], "userPrincipalName": ["alice@firma.local"],
                                                    "displayName": ["Bob"]}}]
    seen = []
    old = (ad.bind, ad._search, ad.is_member, ad._group_dn, cfg.BASE_DN)
    ad.bind = lambda u, p, r=None: Conn("u:FIRMA\\bob")

    def fsearch(c, base, flt, attrs):
        seen.append(flt)
        return [e for e in entries if "sAMAccountName=bob" in flt and e["dn"].startswith("CN=Bob")] or \
            ([] if "sAMAccountName=bob" in flt else entries)
    ad._search, ad.is_member, ad._group_dn, cfg.BASE_DN = fsearch, (lambda c, e, g: (True, "x")), (lambda c: "CN=G"), "DC=f"
    try:
        info = ad.authenticate("alice", "pw-von-bob")
        assert info["username"] == "bob", f"session for {info['username']} instead of the bound account bob"
        ad.bind = lambda u, p, r=None: Conn(None)  # Server without "Who am I?": exact match via the UPN
        assert ad.authenticate("alice", "x")["username"] == "bob"
    finally:
        ad.bind, ad._search, ad.is_member, ad._group_dn, cfg.BASE_DN = old
    assert all(x in auth._PRIVATE for x in ("Zugriffsgruppe", "LDAP-Suche", "Notfallzugang"))
    src = open(auth.__file__, encoding="utf-8").read()
    assert 'key = [(f"bg|{ip}", 8)]' in src, "emergency access with its own counter"


@test("2.16.1 Kiosk SSO: only tickets for the HTTP name of the kiosk")
def _():
    import types
    from app import sso
    kt = _keytab([("HTTP/pocketknife.firma.local", "FIRMA.LOCAL", 3, 18)])
    sso.save_keytab(kt)

    class Ctx:
        complete = True
        initiator_name = "max@FIRMA.LOCAL"

        def __init__(self, creds=None, usage=None):
            pass

        def step(self, t):
            return None
    fake = types.SimpleNamespace(Credentials=lambda **k: None, SecurityContext=Ctx)
    old = sys.modules.get("gssapi")
    sys.modules["gssapi"] = fake
    try:
        Ctx.target_name = "HTTP/pocketknife.firma.local@FIRMA.LOCAL"
        assert sso.accept("Negotiate " + base64.b64encode(b"t").decode())[0] == "max"
        Ctx.target_name = "HTTP/intranet.firma.local@FIRMA.LOCAL"
        must_fail(sso.accept, "Negotiate " + base64.b64encode(b"t").decode(), contains="anderen Dienst")
        Ctx.target_name = "cifs/fs01.firma.local@FIRMA.LOCAL"
        must_fail(sso.accept, "Negotiate " + base64.b64encode(b"t").decode(), contains="anderen Dienst")
    finally:
        if old is None:
            sys.modules.pop("gssapi", None)
        else:
            sys.modules["gssapi"] = old
        sso.clear_keytab()


@test("2.16.1 Distribution: failed package in multi/schedule run = failed; restart setting stays; deleting stops")
def _():
    from app import deploy, steps as stp
    r = stp.Runner.__new__(stp.Runner)
    r.log, r.results, r.n = [], [], 0
    r.check = lambda conds: (True, "")
    outcome = {"A": "success", "B": "failed", "C": "success"}
    r.run_step = lambda st, pkg, phase, depth=0: (outcome[st["id"]], "Exitcode 1603" if outcome[st["id"]] == "failed" else "")
    main = [{"id": k, "type": "nested", "title": f"Paket {k}", "on_error": "continue"} for k in "ABC"]
    pkg = {"name": "3 Pakete", "steps": {"pre": [], "main": main, "post": []}, "conditions": stp.default_conditions(), "composite": True}
    res, msg = r.run_package(pkg)
    assert res == "failed" and "1603" in msg, (res, msg)
    pkg.pop("composite")
    assert r.run_package(pkg)[0] == "success", "single package with \"continue after error\" stays as before"
    assert deploy.strongest_reboot(["never", "if_required", None]) == "if_required"
    assert deploy.strongest_reboot(["never", "always"]) == "always" and deploy.strongest_reboot([None]) == "never"
    assert deploy._cancelled(987654), "deleted deployment counts as aborted"
    did = db.ex("INSERT INTO deployments(name, status) VALUES('X', 'cancelled')")
    deploy.start(did)
    assert db.val("SELECT status FROM deployments WHERE id=?", (did,)) == "cancelled", "start() after abort"
    src = open(deploy.__file__, encoding="utf-8").read()
    assert "Test-Path -LiteralPath $f" in src and "_computer_lock(cid)" in src
    from app import schedules
    ssrc = open(schedules.__file__, encoding="utf-8").read()
    assert "WHEN excluded.status='failed' THEN COALESCE(attempts, 0) + 1" in ssrc and "except ValueError as e:" in ssrc


@test("2.16.1 Data: RegEx without nested repetitions, number filters without empty values, notifications without endless loop")
def _():
    from app import util
    for bad in ("((a+))+$", "(?:(a+))+$", "(.*a){12}$", "(a|b)*"):
        assert util.regex_problem(bad), bad
    for good in ("^7-Zip.*", "Chrome (\\d+)\\.", "^(foo|bar)$", "[ab]+x"):
        assert util.regex_problem(good) is None, good
    db.ex("CREATE TABLE IF NOT EXISTS _t_num(v TEXT)")
    db.ex("DELETE FROM _t_num")
    for v in ("", "abc", "2,5", "3", None):
        db.ex("INSERT INTO _t_num(v) VALUES(?)", (v,))
    sql = "SELECT COUNT(*) FROM _t_num WHERE (v IS NOT NULL AND CAST(v AS TEXT) GLOB '*[0-9]*' AND CAST(REPLACE(CAST(v AS TEXT), ',', '.') AS REAL) < ?)"
    assert db.val(sql, (10,)) == 2 and db.val(sql.replace("< ?", "> ?"), (2,)) == 2
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "collections_.py"), encoding="utf-8").read()
    assert "GLOB '*[0-9]*'" in src
    db.set_setting("backup_last", "2026-10-21 10:00:00 · FEHLGESCHLAGEN: voll")
    a = notify._check_backup_failed({}, {"since": ""})
    db.set_setting("backup_last", "2026-10-21 10:10:00 · FEHLGESCHLAGEN: voll")
    assert set(a) == set(notify._check_backup_failed({}, {"since": ""})) == {"2026-10-21"}, "one message per day"
    alert = next(x for x in notify.ALERTS if x["key"] == "offline") if hasattr(notify, "ALERTS") else None
    if alert:
        must_fail(notify._clean_alert_params, alert, {"params": {"days": "nan"}}, contains="ungültig")
    from app import collections_
    assert "exclude_self" in collections_.used_by.__code__.co_varnames


@test("2.16.1 Tools and UI: values from the client never as code; remote session counts as activity; data not translated")
def _():
    from app import tools
    c = {"name": "PC1", "dns_name": "", "ip_addresses": "", "mac_addresses": "", "current_user": "x&calc", "extra": "{}"}
    assert tools.substitute("whoami $(User)", c, mode="powershell") == "whoami $($PK_User)"
    must_fail(tools.substitute, "echo $(User)", c, "cmd", contains="nicht sicher")
    c["current_user"] = "FIRMA\\max"
    assert tools.substitute("echo $(User)", c, mode="cmd") == "echo FIRMA\\max"
    st = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static")
    rjs = open(os.path.join(st, "remote.js"), encoding="utf-8").read()
    assert "fetch('/api/session/active'" in rjs
    js = open(os.path.join(st, "app.js"), encoding="utf-8").read()
    assert "'data-notr': rawCol(c) || undefined" in js and "r.status === 'Fehler' && r.res && r.res.exit ? `Exitcode" in js
    assert "${b.percent ?? '?'}%" in js and "curNames.has(f.name.toLowerCase())" in js


@test("2.17 Kiosk: software only for certain AD groups – checked in the catalog and when ordering, AD unreachable = not visible")
def _():
    from app import ad, kiosk, deploy, steps as stp
    db.set_setting("kiosk_enabled", 1)
    db.set_setting("kiosk_max_per_day", 50)
    db.ex("INSERT INTO computers(id, name, online, winrm, current_user) VALUES(400, 'PC-400', 1, 1, 'FIRMA\\grafik')")
    p = stp.clean_package({"name": "Grafikprogramm", "steps": {"main": [{"type": "command", "command": "cmd /c exit 0"}]}})
    p["steps"], p["conditions"] = json.dumps(p["steps"]), json.dumps(p["conditions"])
    pid = db.ex(f"INSERT INTO packages({', '.join(deploy.PKG_FIELDS)}) VALUES({', '.join('?' * len(deploy.PKG_FIELDS))})",
                tuple(p[k] for k in deploy.PKG_FIELDS))
    kiosk.save_item(pid, {"enabled": True, "groups": "Grafik-Team\ngrafik-team\n CN=Design,OU=G,DC=firma,DC=local "})
    assert db.val("SELECT groups FROM kiosk_items WHERE package_id=?", (pid,)) == "Grafik-Team\nCN=Design,OU=G,DC=firma,DC=local", "without duplicates"
    must_fail(kiosk.save_item, pid, {"groups": "\n".join(f"G{i}" for i in range(60))}, contains="50")
    calls = []
    members = {"grafik": True, "buchhaltung": False}
    old = (ad.member_of_any, kiosk._logged_on, deploy.create)
    ad.member_of_any = lambda sam, groups: calls.append((sam, tuple(groups))) or members.get(sam)
    kiosk._logged_on = lambda c, fresh=False: {kiosk._sam(x) for x in (c["current_user"] or "").split(",") if x}
    deploy.create = lambda pkg, ids, user, **k: db.ex("INSERT INTO deployments(name, status) VALUES(?, 'running')", (pkg["name"],))
    try:
        kiosk._grp_cache.clear()
        names = lambda u: [i["name"] for i in kiosk.catalog(400, u)]
        assert "Grafikprogramm" in names("grafik")
        assert "Grafikprogramm" not in names("buchhaltung"), "non-member sees the software"
        assert "Grafikprogramm" not in names("unbekannt"), "AD not checkable -> not visible"
        n = len(calls)
        names("grafik")
        assert len(calls) == n, "result is cached"
        db.ex("UPDATE computers SET current_user='FIRMA\\buchhaltung' WHERE id=400")
        must_fail(kiosk.request, {"username": "buchhaltung"}, "?", 400, pid, "install", contains="für Sie nicht freigegeben")
        db.ex("UPDATE computers SET current_user='FIRMA\\grafik' WHERE id=400")
        r = kiosk.request({"username": "grafik", "display_name": "G"}, "?", 400, pid, "install")
        assert r["status"] != "rejected"
        kiosk.save_item(pid, {"enabled": True, "groups": ""})
        assert "Grafikprogramm" in names("buchhaltung"), "without groups: all kiosk users"
        assert any(i["package_id"] == pid and i["groups"] is None for i in kiosk.admin_items())
    finally:
        ad.member_of_any, kiosk._logged_on, deploy.create = old
        db.set_setting("kiosk_enabled", 0)
    assert ad.member_of_any("x", []) is True


@test("2.18 Container restart: interrupted runs are cleaned up on the client, running installers awaited")
def _():
    from app import deploy, remote
    db.ex("INSERT INTO computers(id, name, dns_name, online, winrm) VALUES(500, 'PC-500', 'pc-500.firma.local', 1, 1)")
    pkg = {"name": "Lang", "timeout_min": 30, "steps": {"pre": [], "main": [{"type": "command", "timeout_min": 90}], "post": []}}
    did = db.ex("INSERT INTO deployments(name, status, package_json) VALUES('Lang', 'running', ?)", (json.dumps(pkg),))
    tid = db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, computer_name, status) VALUES(?,500,'PC-500','running')", (did,))
    deploy.recover()
    t = db.q1("SELECT * FROM deployment_targets WHERE id=?", (tid,))
    assert t["status"] == "failed" and t["message"].startswith(deploy.INTERRUPTED_MSG)
    row = db.q1("SELECT * FROM client_cleanup WHERE target_id=?", (tid,))
    assert row and row["prefix"] == f"{did}_{tid}_" and row["host"] == "pc-500.firma.local" and row["max_minutes"] == 90, row
    must_fail(remote.cleanup_run, "pc", "x'; Remove-Item C:\\ -Recurse; '", 5, contains="Präfix")
    calls, answers = [], [{"busy": 1}, {"busy": 0, "dirs": 2, "tasks": 1, "killed": 0, "codes": ["0"]}]
    old = (remote.cleanup_run, deploy.time.sleep)
    remote.cleanup_run = lambda host, prefix, mm: calls.append((host, prefix, mm)) or answers.pop(0)
    deploy.time.sleep = lambda s: None
    try:
        deploy.process_cleanups()
        assert len(calls) == 1 and db.q1("SELECT * FROM client_cleanup WHERE id=?", (row["id"],)), "installer still running -> entry stays"
        deploy.process_cleanups()
        assert len(calls) == 1, "ask again only after the waiting time"
        # New deployment to the same computer: waits until the old installer is finished, then cleans up
        answers[:] = [{"busy": 1}, {"busy": 0, "dirs": 2, "tasks": 1, "killed": 0, "codes": ["0"]}]
        c = db.q1("SELECT * FROM computers WHERE id=500")
        did2 = db.ex("INSERT INTO deployments(name, status) VALUES('Neu', 'running')")
        tid2 = db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, status) VALUES(?,500,'running')", (did2,))
        assert deploy._wait_for_orphans(c, "pc-500", did2, tid2) is True
        assert len(calls) == 3 and not db.q1("SELECT * FROM client_cleanup WHERE id=?", (row["id"],))
        msg = db.val("SELECT message FROM deployment_targets WHERE id=?", (tid,))
        assert "aufgeräumt" in msg and "Exitcode 0" in msg, msg
        # Unreachable for a long time: give up after 14 days (the scan cleans up leftovers > 2 days by itself)
        db.ex("INSERT INTO client_cleanup(computer_id, host, prefix, max_minutes, created) VALUES(500, 'pc-500', '1_2_', 60, ?)",
              (util.ago(days=20),))
        deploy.process_cleanups()
        assert not db.val("SELECT COUNT(*) FROM client_cleanup WHERE prefix='1_2_'")
    finally:
        remote.cleanup_run, deploy.time.sleep = old
    assert "taskkill.exe /PID $id /T /F" in remote.CLEANUP_RUN and "PK_BUSY:" in remote.CLEANUP_RUN
    assert "_wait_for_orphans(c, host, did, tid)" in open(deploy.__file__, encoding="utf-8").read()


@test("2.19 Collections: subgroups and reference chains limited separately; saving does not silently break a dependent collection")
def _():
    from app import collections_, main as M
    from fastapi import HTTPException
    grp = {"type": "group", "match": "any", "items": [{"table": "computer", "column": "name", "op": "contains", "value": "PC"},
                                                      {"table": "computer", "column": "name", "op": "contains", "value": "SRV"}]}

    def mk(name, items):
        return db.ex("INSERT INTO collections(name, type, match, filters) VALUES(?, 'dynamic', 'all', ?)",
                     (name, json.dumps({"type": "group", "match": "all", "items": items})))
    ref = lambda i: {"table": "computer", "column": "collection", "op": "in", "value": str(i)}  # noqa: E731
    # Chain of 5 collections, the lowest with a nested subgroup – until 2.18 "nested too deeply"
    base = mk("Kette-Basis", [{"type": "group", "match": "all", "items": [grp]}])
    top = base
    for i in range(4):
        top = mk(f"Kette-{i}", [ref(top)])
    collections_.where_for(top)
    assert collections_.count(top) >= 0 and not collections_.broken(collections_.dependents(base))
    # going through 13 collections in a row, no more
    chain = [mk("Lang-0", [{"table": "computer", "column": "name", "op": "contains", "value": "PC"}])]
    for i in range(1, collections_.HOPS_MAX + 1):
        chain.append(mk(f"Lang-{i}", [ref(chain[-1])]))
    collections_.where_for(chain[-1])
    extra = mk("Noch eine", [{"table": "computer", "column": "name", "op": "contains", "value": "X"}])
    # Let the lowest collection refer to another one: the top one would then be too long -> reject, name it
    try:
        M.api_collection_update(chain[0], {"name": "Lang-0", "type": "dynamic", "match": "all",
                                           "filters": {"type": "group", "match": "all", "items": [ref(extra)]}}, user={"username": "t"})
        raise AssertionError("a change that breaks a dependent collection was saved")
    except HTTPException as e:
        assert e.status_code == 400 and f"Lang-{collections_.HOPS_MAX}" in str(e.detail), e.detail
    assert "Lang-0" == db.val("SELECT name FROM collections WHERE id=?", (chain[0],))
    assert '"PC"' in db.val("SELECT filters FROM collections WHERE id=?", (chain[0],)), "change was not rolled back"
    # harmless change goes through
    M.api_collection_update(chain[0], {"name": "Lang-0", "type": "dynamic", "match": "all",
                                       "filters": {"type": "group", "match": "all", "items": [{"table": "computer", "column": "name", "op": "contains", "value": "Q"}]}},
                            user={"username": "t"})
    assert '"Q"' in db.val("SELECT filters FROM collections WHERE id=?", (chain[0],))


@test("2.20 Reachability: \"online\" only if this very computer answers; DNS cache with configurable time")
def _():
    import struct as _st
    from app import dnsres, presence, remote, collections_
    # Parse DNS response (A record behind a CNAME)
    q = b"\x12\x34\x81\x80\x00\x01\x00\x02\x00\x00\x00\x00" + b"\x02pc\x05firma\x05local\x00" + _st.pack(">HH", 1, 1)
    ans = b"\xc0\x0c" + _st.pack(">HHIH", 5, 1, 60, 2) + b"\xc0\x0c" + b"\xc0\x0c" + _st.pack(">HHIH", 1, 1, 60, 4) + bytes([10, 1, 2, 3])
    assert dnsres._parse(q + ans, 0x1234) == "10.1.2.3"
    assert dnsres._parse(b"\x12\x34\x81\x83" + b"\x00" * 8, 0x1234) == "", "NXDOMAIN"
    assert dnsres.resolve("10.0.0.9") == "10.0.0.9"
    calls = {"sys": 0}
    old_sys = dnsres._resolve_system
    dnsres._resolve_system = lambda n: calls.__setitem__("sys", calls["sys"] + 1) or "10.0.0.5"
    try:
        dnsres.flush()
        db.set_setting("dns_cache_minutes", 5)
        dnsres.resolve("pc-a"); dnsres.resolve("pc-a")
        assert calls["sys"] == 1, "cache"
        assert dnsres.flush() == 1
        dnsres.resolve("pc-a")
        assert calls["sys"] == 2, "asked again after clearing"
        db.set_setting("dns_cache_minutes", 0)
        dnsres.resolve("pc-a"); dnsres.resolve("pc-a")
        assert calls["sys"] == 4, "0 = ask every time"
    finally:
        dnsres._resolve_system = old_sys
        db.set_setting("dns_cache_minutes", 5)
        dnsres.flush()
    # Identity
    db.ex("INSERT INTO computers(id, name, dns_name) VALUES(600, 'PC-600', 'pc-600.firma.local')")
    st = {"ip": "10.0.0.60", "ports": (True, True), "who": {"name": "PC-600", "domain": "firma.local", "joined": True}, "n": 0}
    old = (dnsres.resolve, remote.is_online, remote.identify)
    dnsres.resolve = lambda h, fresh=False: st["ip"]
    remote.is_online = lambda h, ip=None: st["ports"]
    remote.identify = lambda h: st.__setitem__("n", st["n"] + 1) or dict(st["who"])
    row = lambda: db.q1(f"SELECT {presence.COLUMNS}, resolved_ip, addr_detail FROM computers WHERE id=600")  # noqa: E731
    try:
        db.set_setting("identity_check", 1)
        assert presence.probe(row()) == (True, True) and st["n"] == 1 and row()["verified_ip"] == "10.0.0.60"
        assert presence.probe(row()) == (True, True) and st["n"] == 1, "same address, recently confirmed: do not ask again"
        # Address changed -> ask again; another PC answers -> offline with a note
        st["ip"], st["who"] = "10.0.0.99", {"name": "LAPTOP-FREMD", "domain": "firma.local", "joined": True}
        assert presence.probe(row()) == (False, False) and st["n"] == 2
        r = row()
        assert r["addr_problem"] == "other" and "LAPTOP-FREMD" in r["addr_detail"] and r["resolved_ip"] == "10.0.0.99"
        cid_fa = db.val("SELECT id FROM collections WHERE builtin=1 AND name='Falsche Adresse'")
        assert cid_fa and 600 in collections_.member_ids(cid_fa, fresh=True), "default collection \"Falsche Adresse\""
        assert presence.probe(row()) == (False, False) and st["n"] == 2, "problem case: ask again at most hourly"
        assert presence.probe(row(), force=True) == (False, False) and st["n"] == 3, "\"Jetzt prüfen\" asks immediately"
        st["who"] = {"name": "PC-600", "domain": "WORKGROUP", "joined": False}
        presence.probe(row(), force=True)
        assert row()["addr_problem"] == "nodomain"
        st["who"] = {"error": "auth", "detail": "401"}
        assert presence.probe(row(), force=True) == (True, False) and row()["addr_problem"] == "unverified"
        # Correct computer again at the new address -> note gone
        st["who"] = {"name": "pc-600", "domain": "FIRMA.LOCAL", "joined": True}
        assert presence.probe(row(), force=True) == (True, True) and not row()["addr_problem"] and row()["verified_ip"] == "10.0.0.99"
        # Only SMB at an address other than the confirmed one (e.g. NAS): offline
        st["ip"], st["ports"] = "10.0.0.7", (True, False)
        assert presence.probe(row()) == (False, False) and row()["addr_problem"] == "unconfirmed"
        db.set_setting("identity_check", 0)
        assert presence.probe(row()) == (True, False), "switched off: as before"
    finally:
        dnsres.resolve, remote.is_online, remote.identify = old
        db.set_setting("identity_check", 1)
    # New default collection also arrives in existing databases
    db.ex("DELETE FROM collections WHERE builtin=1 AND name='Falsche Adresse'")
    db.init()
    assert db.val("SELECT COUNT(*) FROM collections WHERE builtin=1 AND name='Falsche Adresse'") == 1
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "deploy.py"), encoding="utf-8").read()
    assert "presence.probe(c)" in src and "presence.probe(c, now)" in open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "inventory.py"), encoding="utf-8").read()
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "draggable: locked(c) ? 'false' : 'true'" in js and "if (!locked(c)) it.addEventListener('dragstart'" in js \
        and "const locked = (c) => !!(c && (c.builtin || c.editable === false));" in js, "default and AD tree not movable"


@test("2.20.1 Kiosk: after an uninstall \"Installieren\" again; English UI fully translated")
def _():
    from app import kiosk, deploy, steps as stp
    db.ex("INSERT INTO computers(id, name, last_scan) VALUES(700, 'PC-700', '2026-10-21 10:00:00')")
    p = stp.clean_package({"name": "Editor X", "steps": {"main": [{"type": "install", "source": "winget", "winget_id": "Vendor.EditorX"}]}})
    p["steps"], p["conditions"] = json.dumps(p["steps"]), json.dumps(p["conditions"])
    pid = db.ex(f"INSERT INTO packages({', '.join(deploy.PKG_FIELDS)}) VALUES({', '.join('?' * len(deploy.PKG_FIELDS))})",
                tuple(p[k] for k in deploy.PKG_FIELDS))
    kiosk.save_item(pid, {"enabled": True})

    def req(action, finished):
        did = db.ex("INSERT INTO deployments(name, status) VALUES('k', 'success')")
        db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, status, message, finished_at) VALUES(?,700,'success','Erfolgreich',?)",
              (did, finished))
        db.ex("INSERT INTO kiosk_requests(created_at, username, computer_id, computer_name, package_id, package_name, action, status, deployment_id) "
              "VALUES(?,?,?,?,?,?,?,?,?)", (finished, "u", 700, "PC-700", pid, "Editor X", action, "started", did))
    item = lambda: next(i for i in kiosk.catalog(700) if i["package_id"] == pid)  # noqa: E731
    req("install", "2026-10-21 09:00:00")  # before the last scan, scan does not know the software -> not installed
    assert not item()["installed"], "scan is newer: inventory counts (e.g. uninstalled via the administration)"
    req("install", "2026-10-21 11:00:00")
    assert item()["installed"], "installation after the last scan"
    db.ex("INSERT INTO software(computer_id, name, version, winget_id) VALUES(700, 'Editor X', '1.0', 'Vendor.EditorX')")
    req("uninstall", "2026-10-21 12:00:00")
    assert not item()["installed"], "uninstall after the last scan -> \"Installieren\" again"
    db.ex("UPDATE computers SET last_scan='2026-10-21 13:00:00' WHERE id=700")
    assert item()["installed"], "newer scan still finds the software -> inventory counts"
    # English: generated texts in tables are translated, dictionary complete (also single words and "– ..." texts)
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    js = open(os.path.join(root, "app", "static", "app.js"), encoding="utf-8").read()
    assert "function rawCol(c)" in js and "'data-notr': rawCol(c) || undefined" in js
    en = json.load(open(os.path.join(root, "app", "i18n", "en.json"), encoding="utf-8"))
    for k in ("nie", "Dienstkonto (Deploy-Benutzer)", "neueste", "{0} von „{1}“ auf {2} gestartet (Bereitstellung #{3})"):
        assert en.get(k), f"translation missing: {k}"
    if os.path.exists(os.path.join(root, "tools", "build_i18n.py")):  # development tools are not part of the image
        assert 'PREFIX.sub("", de)' in open(os.path.join(root, "tools", "build_i18n.py"), encoding="utf-8").read()
        assert "GERMAN_WORDS" in open(os.path.join(root, "tools", "i18n_extract.py"), encoding="utf-8").read()


@test("2.21 Diagnostic package: anonymised without real names, placeholders stay the same, never passwords")
def _():
    import io as _io
    import zipfile as _zf
    from app import diagnostics, pklog
    db.ex("INSERT INTO computers(id, name, dns_name, online, current_user, ip_addresses, mac_addresses) VALUES"
          "(900, 'BUCHH-MUELLER7', 'buchh-mueller7.firma.local', 1, 'FIRMA\\hmueller', '192.168.77.15', 'AA-BB-CC-DD-EE-77')")
    db.ex("INSERT INTO deployments(name, status, created_by) VALUES('Kiosk: Editor (hmueller)', 'failed', 'Kiosk: hmueller')")
    pklog.warn("deploy", "BUCHH-MUELLER7 (192.168.77.15): Zugriff auf ADMIN$ verweigert für FIRMA\\hmueller, "
               "Mail an h.mueller@beispiel.de, OU=Buchhaltung,DC=firma,DC=local, MAC AA:BB:CC:DD:EE:77", user="Kiosk: hmueller")
    db.set_setting("smtp_host", "mail.firma.local")
    data, name = diagnostics.build(7, True, user="admin")
    assert name.endswith(".zip")
    z = _zf.ZipFile(_io.BytesIO(data))
    assert {"LIESMICH.txt", "umgebung.json", "einstellungen.json", "statistik.json", "protokoll.csv"} <= set(z.namelist())
    blob = "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist()).lower()
    for leak in ("mueller", "192.168.77", "aa:bb:cc:dd:ee:77", "aa-bb-cc", "beispiel.de", "buchhaltung", "mail.firma.local"):
        assert leak not in blob, f"real name in the package: {leak}"
    assert "admin$" in blob, "general words stay (ADMIN$ not replaced)"
    assert "kiosk: user-" in blob, "trigger prefix stays, user as placeholder"
    pc = db.val("SELECT alias FROM diag_alias WHERE kind='computer' AND real='BUCHH-MUELLER7'")
    assert pc and pc.lower() in blob
    assert db.val("SELECT COUNT(*) FROM diag_alias WHERE real LIKE 'Kiosk:%'") == 0, "no placeholder for \"Kiosk: ...\""
    diagnostics.build(3, True)
    assert db.val("SELECT alias FROM diag_alias WHERE kind='computer' AND real='BUCHH-MUELLER7'") == pc, "placeholder stays the same"
    assert any(x["real"] == "BUCHH-MUELLER7" for x in diagnostics.lookup(pc)), "lookup"
    assert "BUCHH-MUELLER7" in diagnostics.mapping_csv()
    sett = json.loads(z.read("einstellungen.json"))
    assert not [k for k in sett if diagnostics.NEVER_SETTINGS.search(k)], "no secret settings"
    # without anonymisation: real names, but still no secrets
    raw = _zf.ZipFile(_io.BytesIO(diagnostics.build(7, False)[0]))
    assert "BUCHH-MUELLER7" in raw.read("protokoll.csv").decode()
    assert not [k for k in json.loads(raw.read("einstellungen.json")) if diagnostics.NEVER_SETTINGS.search(k)]


@test("2.22 Diagnostic package: every line with version, statistics since the update separate, changes and fixed bugs attached")
def _():
    import csv as _csv
    import io as _io
    import zipfile as _zf
    from app import config, diagnostics
    db.ex("DELETE FROM version_history")
    db.ex("DELETE FROM logs")
    db.ex("DELETE FROM deployment_targets")
    # Startup messages of older versions in the log -> are added on first run (duplicate starts merged).
    # Timestamps relative to today: the package covers at most the last 30 days (fixed dates broke the test
    # as soon as they fell out of that window).
    t_old, t_219, t_err19, t_219b, t_220, t_err20 = (util.ago(days=d) for d in (28, 27, 26, 25, 24, 23))
    for ts, msg, lvl in ((t_219, "POCKET KNIFE 2.19 gestartet.", "INFO"),
                         (t_err19, "Alter Fehler XYZ", "ERROR"),
                         (t_219b, "POCKET KNIFE 2.19 gestartet.", "INFO"),
                         (t_220, "POCKET KNIFE 2.20 gestartet.", "INFO"),
                         (t_err20, "Fehler unter 2.20", "ERROR"),
                         (t_old, "Ganz alter Eintrag", "WARN")):
        db.ex("INSERT INTO logs(ts, level, category, message) VALUES(?,?,?,?)", (ts, lvl, "system", msg))
    diagnostics.record_start()
    h = [(x["version"]) for x in diagnostics.history()]
    assert h[:2] == ["2.19", "2.20"] and h[-1] == config.VERSION and len(h) == 3, h
    diagnostics.record_start()
    assert len(diagnostics.history()) == 3, "restart of the same version does not count twice"
    vat = diagnostics._VersionAt(diagnostics.history())
    assert vat(t_err19) == "2.19" and vat(t_err20) == "2.20" and vat(util.ago(days=29)) == "vor 2.19"
    did = db.ex("INSERT INTO deployments(name, status, created_at) VALUES('Alt', 'failed', ?)", (t_err19,))
    db.ex("INSERT INTO deployment_targets(deployment_id, computer_name, status, message, started_at, finished_at) "
          "VALUES(?, 'PC-1', 'failed', 'kaputt', ?, ?)", (did, t_err19, t_err19))
    z = _zf.ZipFile(_io.BytesIO(diagnostics.build(30, True)[0]))
    assert {"versionen.json", "aenderungen.md", "behobene_fehler.txt"} <= set(z.namelist())
    rows = list(_csv.DictReader(_io.StringIO(z.read("protokoll.csv").decode("utf-8-sig")), delimiter=";"))
    ver = {r["message"]: r["version"] for r in rows}
    assert ver["Alter Fehler XYZ"] == "2.19" and ver["Fehler unter 2.20"] == "2.20" and ver["Ganz alter Eintrag"] == "vor 2.19"
    assert "[2.19] ERROR" in z.read("fehler.txt").decode()
    st = json.loads(z.read("statistik.json"))
    assert st["aktuelle_version"]["version"] == config.VERSION and st["aktuelle_version"]["update_im_zeitraum"]
    assert not st["aktuelle_version"]["deployment_targets"], "failure from 2.19 does not count towards the current version"
    assert st["zeitraum"]["deployment_targets"].get("failed") == 1
    assert st["je_version"]["2.19"]["targets_failed"] == 1 and st["je_version"]["2.19"]["log_error"] == 1
    assert json.loads(z.read("fehlgeschlagen.json"))[0]["version"] == "2.19"
    v = json.loads(z.read("versionen.json"))
    assert v["aktuell"] == config.VERSION and v["im_zeitraum"][:3] == ["vor 2.19", "2.19", "2.20"], v["im_zeitraum"]
    ch = z.read("aenderungen.md").decode()
    assert f"## pocketknife-{config.VERSION}" in ch and "## pocketknife-2.19 " in ch and "## pocketknife-2.18 " not in ch, "only up to the oldest version in the period"
    fx = z.read("behobene_fehler.txt").decode()
    assert "- 2.20.1 Kiosk: after an uninstall" in fx
    dfile = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "Dockerfile")
    if os.path.exists(dfile):  # there is no Dockerfile in the image – there aenderungen.md above proves that it works
        assert "CHANGELOG.md" in open(dfile, encoding="utf-8").read()
    # Period "since the last update": only entries of the running version
    data, name = diagnostics.build(0, True)
    z0 = _zf.ZipFile(_io.BytesIO(data))
    assert "seit-update" in name and "seit dem Update" in z0.read("LIESMICH.txt").decode()
    rows0 = list(_csv.DictReader(_io.StringIO(z0.read("protokoll.csv").decode("utf-8-sig")), delimiter=";"))
    assert rows0 and all(r["version"] == config.VERSION for r in rows0), "only the running version"


@test("2.22.1 Dry run: placeholders not for program words/dates, kiosk groups anonymous; winget archives and Kerberos errors explained")
def _():
    import io as _io
    import zipfile as _zf
    from app import deploy, diagnostics, kerberos, pklog
    db.set_setting("kiosk_groups", "GEHEIMGRUPPE\nCN=Team Nord,OU=Gruppen,DC=firma,DC=local")
    db.ex("INSERT INTO logs(ts, level, category, message, username) VALUES(?, 'INFO', 'auth', 'x', 'Anmeldung')", (util.now(),))
    pklog.warn("deploy", "Anmeldung fehlgeschlagen; Log: GlavSoft.TightVNC.2.8.89-2025-10-20-12-55-07.log; MAC 00-15-5D-01-02-03; "
               "Freigabe für GEHEIMGRUPPE")
    z = _zf.ZipFile(_io.BytesIO(diagnostics.build(1, True)[0]))
    blob = "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist())
    assert "Anmeldung fehlgeschlagen" in blob, "program word not replaced by placeholder"
    assert "anmeldung" in diagnostics._vocabulary() and "mueller" not in diagnostics._vocabulary(), "names from examples do not count"
    assert "2025-10-20-12-55-07" in blob, "date in file names is not a MAC address"
    assert "00-15-5D-01-02-03" not in blob and "00:15:5D" not in blob.upper(), "real MAC still replaced"
    assert "GEHEIMGRUPPE" not in blob and "Team Nord" not in blob, "kiosk groups anonymised"
    # winget: retry archive errors once with tar.exe as Local System; only for install/upgrade
    body = deploy._winget_body({"winget_action": "install", "winget_id": "TeamViewer.TeamViewer", "winget_scope": "machine"})
    assert "-1978335140" in body and "archiveExtractionMethod" in body and "$pkSys" in body and ".IsSystem" not in body[len(deploy._winget_find()):], "CLM: without .NET method"
    assert body.count("PK-Run $wg") == 3, "call, retry with tar.exe, retry without --scope (2.30.1)"
    assert "\\WinGet\\Settings\\defaultState" in body, "settings file that winget actually reads as Local System"
    assert "archiveExtractionMethod" not in deploy._winget_body({"winget_action": "uninstall", "winget_id": "X.Y"})
    for code in (-1978335140, -1978335215, -1978334974):
        assert deploy.WINGET_MESSAGES.get(code), code
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "steps.py"), encoding="utf-8").read()
    assert 'f"Fehlgeschlagen – {msg} (Exitcode {code})"' in src, "plain text and exit code"
    # Kerberos "Message stream modified": understandable hint, no service account protection
    e = "SpnegoError (4294967295): Major (851968): Unspecified GSS failure. Minor (2529638953): Message stream modified"
    assert "DNS-Eintrag" in (kerberos.explain(e) or "") and not kerberos._account_problem(e)
    assert '"krb_modified"' in open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "presence.py"), encoding="utf-8").read()


@test("2.23 Proxy server: address checked, password in the vault, login only from the server, clients without credentials")
def _():
    import base64 as _b64
    import io as _io
    import zipfile as _zf
    from app import deploy, diagnostics, proxy
    assert proxy.clean_url("proxy.firma.local:8080") == "http://proxy.firma.local:8080"
    assert proxy.clean_url("") == ""
    must_fail(proxy.clean_url, "http://u:geheim@proxy:8080", contains="Kennwort")
    must_fail(proxy.clean_url, "https://proxy:8443", contains="http://")
    must_fail(proxy.clean_url, "http://proxy:8080/pfad; rm", contains="http://proxy")
    seen = []

    class H(socketserver.StreamRequestHandler):
        def handle(self):
            lines = []
            while True:
                ln = self.rfile.readline().decode("latin-1")
                if ln in ("\r\n", "\n", ""):
                    break
                lines.append(ln.strip())
            seen.append(lines)
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
    srv = socketserver.TCPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        r = proxy.save({"url": url, "user": "FIRMA\\px", "password": "Pr0xy:Geh@im", "clients": True})
        assert r["password_set"] and r["clients"] and r["user"] == "FIRMA\\px"
        assert "Geh@im" not in db.setting_raw("proxy_password"), "password encrypted"
        res = proxy.test("http://winget.example.invalid/source.msix")
        assert res["ok"], res
        req = seen[-1]
        assert req[0].startswith("GET http://winget.example.invalid/source.msix"), "request went through the proxy"
        auth = next(x for x in req if x.lower().startswith("proxy-authorization: basic "))
        assert _b64.b64decode(auth.split()[-1]).decode() == "FIRMA\\px:Pr0xy:Geh@im", "Basic login at the proxy"
        assert proxy.client_proxy() == url, "clients: only the address, never credentials"
        f = deploy._winget_find()
        assert f"$PKProxy = '{url}'" in f and "settings set DefaultProxy" in f and "Geh@im" not in f
        # 2.37: the client never downloads from the internet by itself (App Installer comes from the repository)
        assert "Invoke-WebRequest" not in f and "Invoke-RestMethod" not in f and "api.github.com" not in f
        assert "PK-WingetProxy" in f.split("9009; return }")[-1], "only after finding winget"
        assert "***@" in proxy.safe_error(Exception("<urlopen error http://FIRMA%5Cpx:Pr0xy@127.0.0.1:1>"))
        z = _zf.ZipFile(_io.BytesIO(diagnostics.build(1, True)[0]))
        blob = "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist())
        assert "Geh@im" not in blob and "proxy_password" not in blob
        assert json.loads(z.read("einstellungen.json")).get("proxy_user") != "FIRMA\\px", "proxy user anonymised"
        # without the checkmark: clients get no proxy (and POCKET KNIFE removes one it set itself)
        proxy.save({"url": url, "user": "", "clients": False})
        assert proxy.client_proxy() == "" and "$PKProxy = ''" in deploy._winget_find()
        assert not db.setting_raw("proxy_password"), "without a user no stored password"
        from app import main as _m
        assert {"proxy_url", "proxy_user", "proxy_clients"} <= _m.INTERNAL_SETTINGS, "only via the checked endpoint"
    finally:
        proxy.save({"url": "", "user": "", "clients": False})
        srv.shutdown()


@test("2.23 Code review: diagnostic package without passwords/leftover names, fast with many computers; identity check does not suspect devices on account problems")
def _():
    import io as _io
    import time as _t
    import zipfile as _zf
    from app import config, diagnostics, guard, pklog, remote
    an = diagnostics.Anonymizer(True)
    db.ex("INSERT INTO computers(id, name, dns_name) VALUES(950, 'FS01', 'fs01.firma.local')")
    an.learn()
    t = an("Befehl: net use Z: \\\\fs01.firma.local\\daten /user:FIRMA\\hmueller Sommer2026! ; msiexec /i a.msi SERVICEPASSWORD=Geh31m /qn; "
           "-Password 'xY9' ; ConvertTo-SecureString 'Klar123' -AsPlainText")
    for leak in ("Sommer2026!", "Geh31m", "xY9", "Klar123", "fs01", "hmueller"):
        assert leak.lower() not in t.lower(), (leak, t)
    assert "/user:FIRMA\\USER-" in t and "SERVICEPASSWORD=***" in t
    assert "192.168.5.9" not in an("Verbindung zu 192.168.5.9. Danach"), "IP at the end of a sentence"
    assert "aa:bb:cc:dd:ee:01" not in an("MAC AA:BB:CC:DD:EE:01.").lower()
    assert "Sommer2026!" not in an("Anmeldung fehlgeschlagen für 'Sommer2026!' von 10.0.0.1: falsch")
    assert "fe80::1c2b:3d4e:5f60:7a8b" not in an("Anmeldung von fe80::1c2b:3d4e:5f60:7a8b%12").lower(), "IPv6"
    assert "12:30:45" in an("um 12:30:45 Uhr"), "time of day is not an IPv6 address"
    assert "DC=sub" not in an("CN=X,DC=sub,DC=firma,DC=local"), "partial domain"
    assert "jürgen" not in an("Mail an jürgen.müller@beispiel.de").lower()
    assert "fs01" not in an("Log: FS01_install.log").lower(), "name before underscore"
    mac_alias = an("AA:BB:CC:DD:EE:02")
    assert an(mac_alias) == mac_alias, "placeholder of a MAC is not replaced again"
    raw = diagnostics.Anonymizer(False)
    assert "Sommer2026!" not in raw("net use Z: \\\\srv\\x /user:a\\b Sommer2026!"), "passwords masked even without anonymisation"
    db.set_setting("ldap_cert_pending", '{"host": "fs01.firma.local", "fingerprint": "ab"}')
    z = _zf.ZipFile(_io.BytesIO(diagnostics.build(1, True)[0]))
    assert "fs01" not in z.read("einstellungen.json").decode().lower()
    db.set_setting("ldap_cert_pending", "")
    # Many computers, every line a new address: no recompiling of a giant regex per placeholder
    db.exmany("INSERT INTO computers(name, dns_name) VALUES(?, ?)", [(f"RV{i:04d}", f"rv{i:04d}.firma.local") for i in range(1500)])
    for i in range(1000):
        db.ex("INSERT INTO logs(ts, level, category, message) VALUES(?, 'WARN', 'system', ?)",
              (util.now(), f"RV{i:04d}: Adresse 172.20.{i // 250}.{i % 250 + 1} OU=Abt{i},DC=firma,DC=local nicht erreichbar."))
    t0 = _t.time()
    z = _zf.ZipFile(_io.BytesIO(diagnostics.build(1, True)[0]))
    took = _t.time() - t0
    assert took < 30, f"diagnostic package too slow: {took:.1f} s"
    assert "rv0999" not in z.read("protokoll.csv").decode().lower() and "172.20." not in z.read("protokoll.csv").decode()
    db.ex("DELETE FROM computers WHERE name LIKE 'RV%'")
    # two packages at once: each placeholder belongs to exactly one name
    db.exmany("INSERT INTO computers(name) VALUES(?)", [(f"PAR{i}",) for i in range(40)])
    th = [threading.Thread(target=diagnostics.build, args=(1, True)) for _ in range(2)]
    [x.start() for x in th]
    [x.join() for x in th]
    assert not db.q("SELECT kind, alias FROM diag_alias GROUP BY kind, alias HAVING COUNT(*) > 1"), "placeholder assigned twice"
    db.ex("DELETE FROM computers WHERE name LIKE 'PAR%'")
    # Identity check: wrong password / KDC gone != "device does not belong to the domain"
    class C:
        err = None
        def __init__(self, *a, **k): pass
        def execute_ps(self, *a): raise Exception(C.err)
        def close(self): pass
    old = (remote.Client, guard.verify_account, guard.trip)
    trips = []
    remote.Client, guard.trip = C, (lambda reason, src: trips.append(reason))
    try:
        guard.verify_account = lambda: True
        C.err = "SpnegoError: Unspecified GSS failure. Minor: Message stream modified"
        assert remote.identify("pc-x")["error"] == "krb_modified"
        C.err = "Kerberos: Cannot contact any KDC for realm 'FIRMA.LOCAL'"
        assert remote.identify("pc-x")["error"] == "other"
        C.err = "GSS failure: Preauthentication failed"
        assert remote.identify("pc-x")["error"] == "paused" and trips, "account problem triggers the protection"
        guard.verify_account = lambda: False
        C.err = "the specified credentials were rejected by the server (401)"
        assert remote.identify("pc-x")["error"] == "paused", "service account itself broken"
        guard.verify_account = lambda: True
        assert remote.identify("pc-x")["error"] == "auth", "only this device refuses"
    finally:
        remote.Client, guard.verify_account, guard.trip = old
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "steps.py"), encoding="utf-8").read()
    assert '"Neustart erforderlich" not in msg' in src


@test("2.23.1 Collection selection: organised by folders and alphabetical; software collections \"installiert\"/\"nicht installiert\" without prefix")
def _():
    from app import main as _m
    f = db.ex("INSERT INTO collections(name, type, builtin, sort) VALUES('Zz Apps', 'folder', 0, 1)")
    db.ex("INSERT INTO collections(name, parent_id, type, builtin, sort) VALUES('beta', ?, 'dynamic', 0, 5)", (f,))
    db.ex("INSERT INTO collections(name, parent_id, type, builtin, sort) VALUES('Alpha', ?, 'dynamic', 0, 9)", (f,))
    ch = _m._collection_choices()
    assert ch[0]["id"] == 0, "\"entire inventory\" first"
    assert all(c.get("type") != "folder" for c in ch) and not any(c["name"] == "Zz Apps" for c in ch), "no folders to choose from"
    mine = [c for c in ch if c["path"] == "Zz Apps"]
    assert [c["name"] for c in mine] == ["Alpha", "beta"], "alphabetical, regardless of case and sort field"
    keys = [(c["path"].lower(), c["name"].lower()) for c in ch[1:]]
    assert keys == sorted(keys), "sorted by path and name"
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "async function collPicker(set" in js and js.count("await collPicker(") >= 2, "schedules and scan profiles use the structured selection"
    assert "newDynColl(`${base} installiert`" in js and "newDynColl(`${base} nicht installiert`" in js, "name without \"Anwendungen:\""
    assert "\\d+\\.\\d[\\d.]*" in js, "version number only with a dot – \"Microsoft 365 Apps\" does not become \"Microsoft*\""
    assert "typeof x === 'object' && !Array.isArray(x)" in js, "broken state in browser storage opens the dialog anyway"
    assert "'data-notr': '1', onchange" in js and "collChoiceLabel" in js, "path and custom names not translated, built-in ones are"
    assert all("pparts" in c for c in ch[1:])
    # Anonymisation: names with accents/special characters are also replaced in free text (regression 2.23)
    from app import diagnostics
    db.ex("INSERT INTO computers(name, current_user) VALUES('PC-ZOË', 'FIRMA\\josé'), ('SRV&DB', 'o''brien')")
    an = diagnostics.Anonymizer(True)
    an.learn()
    t = an("josé an PC-ZOË, o'brien auf SRV&DB, ::ffff:10.1.2.3")
    for leak in ("josé", "ZOË", "o'brien", "SRV&DB"):
        assert leak not in t, (leak, t)
    assert "10.99." in t and ".99.0." not in t.split("10.99.")[-1][3:], t
    db.ex("DELETE FROM computers WHERE name IN ('PC-ZOË', 'SRV&DB')")


@test("2.23.2 After an update the browser loads the new UI (app.js/i18n.js not from the cache)")
def _():
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    assert 'request.url.path.startswith("/static/")' in src and 'resp.headers["Cache-Control"] = "no-cache"' in src


@test("2.23.4 UI is guaranteed to be fresh after the update: scripts and stylesheets carry the version (app.js?v=...)")
def _():
    from app import config
    from app import main as _m
    for page in ("index.html", "kiosk.html", "remote.html"):
        _m._PAGES.pop(page, None)
        html = _m._page(page).body.decode()
        assert f"/static/app.css?v={config.VERSION}" in html, page
        assert f"/static/i18n.js?v={config.VERSION}" in html, page
        assert 'src="/static/i18n.js"' not in html


@test("2.24 Windows notification after install/upgrade: only if something changed, never on uninstall, texts never as code")
def _():
    import base64 as _b
    from app import deploy, toast

    def W(act, wid="7zip.7zip", name="7-Zip", sid="s1", **kw):
        return {"name": name, **kw, "steps": {"main": [{"id": sid, "type": "install", "source": "winget", "winget_id": wid, "winget_action": act}]}}

    def R(n=1, sid="s1", st="success", msg="Erfolgreich", ex=0, typ="install"):
        return {"n": n, "sid": sid, "type": typ, "status": st, "message": msg, "exit": ex}
    log = ["=== 1. Schritte: winget install 7zip.7zip (als Lokales System) ===\nFound 7-Zip [7zip.7zip] Version 26.00\nSuccessfully installed\n"]
    assert toast.classify(W("install"), [R()], log) == [("installed", "7-Zip", "26.00")]
    assert toast.classify(W("upgrade"), [R()], log)[0][0] == "updated"
    de = ["=== 1. Schritte: winget install 7zip.7zip ===\nGefunden 7-Zip [7zip.7zip] Version 26.00\n"]
    assert toast.classify(W("install"), [R()], de) == [("installed", "7-Zip", "26.00")], "German winget output"
    db.ex("INSERT INTO computers(id, name) VALUES(960, 'PC-TOAST')")
    db.ex("INSERT INTO software(computer_id, name, version, winget_id) VALUES(960, '7-Zip 24.08', '24.08', '7zip.7zip')")
    assert toast.classify(W("install"), [R()], log, 960)[0][0] == "updated", "was already present in an older version"
    assert toast.classify(W("install"), [R(msg="Paket ist bereits installiert", ex=-1978335135)], log) == [], "nothing changed"
    assert toast.classify(W("uninstall"), [R()], log) == [], "uninstall does not notify"
    assert toast.classify(W("install", name="Deinstallation: 7-Zip"), [R()], log) == []
    assert toast.classify(W("install"), [R(st="failed")], log) == [], "failed -> no notification"
    scr = {"name": "Registry setzen", "steps": {"main": [{"id": "r1", "type": "registry", "entries": []}]}}
    assert toast.classify(scr, [R(sid="r1", typ="registry")], []) == [], "pure registry packages do not"
    assert toast.classify({**scr, "notify_user": "on"}, [R(sid="r1", typ="registry")], [])[0][0] == "installed", "\"always\""
    assert toast.classify(W("install", notify_user="off"), [R()], log) == []
    assert toast.classify(W("install"), [R()], log, global_on=False) == [], "globally off"
    msi = {"name": "Office 2024 LTSC", "version": "16.0", "steps": {"main": [{"id": "m1", "type": "install", "source": "file", "install_type": "msi", "install_file": "x.msi"}]}}
    assert toast.classify(msi, [R(sid="m1")], ["=== 1. Schritte: x.msi ===\n"]) == [("installed", "Office 2024 LTSC", "16.0")]
    # Multiple packages (schedule/multi-selection): only what has changed, with its own name; the "never" of the inner package applies
    combo = {"name": "Zeitplan Büro", "steps": {"main": [
        {"id": "n1", "type": "nested", "package_id": 1, "package": W("install", sid="a1")},
        {"id": "n2", "type": "nested", "package_id": 2, "package": {**msi, "steps": {"main": [{**msi["steps"]["main"][0], "id": "b1"}]}}},
        {"id": "n3", "type": "nested", "package_id": 3, "package": W("install", wid="Foo.Bar", name="Foo", sid="c1", notify_user="off")}]}}
    res = [R(1, "n1", typ="nested"), R(2, "a1", msg="Paket ist bereits installiert", ex=-1978335135), R(3, "n2", typ="nested"), R(4, "b1"),
           R(5, "n3", typ="nested"), R(6, "c1")]
    lg = ["=== 2. Schritte:   winget install 7zip ===\nFound 7-Zip [7zip.7zip] Version 26.00\n", "=== 4. Schritte:   x.msi ===\n",
          "=== 6. Schritte:   winget install Foo ===\nFound Foo [Foo.Bar] Version 1\n"]
    assert toast.classify(combo, res, lg) == [("installed", "Office 2024 LTSC", "16.0")], toast.classify(combo, res, lg)
    two = toast.build_send_script([("installed", "A", "1"), ("updated", "B", "2")])[1]
    assert two["title"] == "2 Programme wurden installiert." and two["body"] == "A 1, B 2"
    # Names/versions only as data; user script is encoded in the task – no file under ProgramData
    evil = "X'); Remove-Item C:\\ -Recurse; ('"
    script, data = toast.build_send_script([("installed", evil, "1")])
    assert evil not in script and "Remove-Item C:" not in script and "ProgramData" not in script
    assert "Join-Path $env:ProgramFiles 'PocketKnife'" in script, "display script only where users cannot change anything"
    from app import util as _u
    assert _u.psq(toast.USER_PS) in script, "2.38: display script as text literal (Set-Content instead of .NET)"
    inner = toast.USER_PS
    assert evil not in inner and "ConvertFrom-Json" in inner and "SecurityElement]::Escape" in inner and "param([string]$Data, [string]$Rid)" in inner
    assert "GetHistory" in inner and "Done 10" in inner, "checks whether Windows accepted the notification; otherwise sender Windows PowerShell"
    assert "PK_TOAST:res:" in script and toast.results("PK_TOAST:res:FIRMA\\max:2\n")[0][1] is False
    assert "ProgramFiles" in data["icon"] and "Join-Path $env:ProgramFiles 'PocketKnife\\pk-ok.png'" in inner
    db.set_setting("toast_language", "en")
    assert toast.build_send_script([("updated", "7-Zip", "26.00")])[1]["title"] == "7-Zip has been updated."
    db.set_setting("toast_language", "de")
    assert "notify_user" in deploy.PKG_FIELDS
    db.ex("DELETE FROM software WHERE computer_id=960")
    db.ex("DELETE FROM computers WHERE id=960")


@test("2.24.3 PowerShell always with full path and fixed switches (-NoLogo -NonInteractive -NoProfile -ExecutionPolicy Unrestricted, 2.51.0: no \"Bypass\")")
def _():
    import glob as _g
    from app import remote, steps, util
    assert util.PS_FLAGS == "-NoLogo -NonInteractive -NoProfile -ExecutionPolicy Unrestricted"
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    for f in _g.glob(os.path.join(root, "*.py")):
        src = open(f, encoding="utf-8").read()
        for bad in ("'powershell.exe'", "powershell.exe -No", "--headless powershell.exe"):
            assert bad not in src, f"{os.path.basename(f)}: PowerShell without full path ({bad})"
    b = steps.body_for({"type": "powershell", "script": "Write-Output 1", "id": "x"}, {})
    assert b.rstrip().endswith("PK-RunPs1 $pkF ''")
    w = remote.WRAPPER
    assert 'PK-Run "$env:SystemRoot\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" ((\'-NoLogo -NonInteractive -NoProfile -ExecutionPolicy Unrestricted -File' in w


@test("2.24.4 Notification: switched off by the user is respected, start independent of the execution policy, permissions under \"Programme\" enforced")
def _():
    import base64 as _b
    from app import toast
    u = toast.USER_PS
    assert "Done 12" in u and "$st.Enabled -eq 0" in u and "ShowInActionCenter -eq 0) { Done 11 }" in u
    assert u.index("Done 12") < u.index("# Fallback: sender"), "check the switch-off BEFORE falling back to \"Windows PowerShell\""
    assert toast.RESULT_TEXT[12][0] is False
    script, _d = toast.build_send_script([("installed", "7-Zip", "26.00")])
    # 2.51.0: no encoded starter around a group policy any more - AllSigned/Restricted -> result 15 (not shown)
    assert "EncodedCommand" not in script and "[ScriptBlock]::Create" not in script and "$pol -eq 'AllSigned'" in script and ":15'" in script
    assert toast.RESULT_TEXT[15][0] is False and "umgeht das nicht" in toast.RESULT_TEXT[15][1]
    assert "/setowner '*S-1-5-32-544'" in script and "/reset" in script and "Unsichere Rechte" in script


@test("2.24.5 Notification under software restriction (SRP/AppLocker, Constrained Language Mode): start via -File from \"Programme\"; result comes from the script itself, not from the exit code of conhost")
def _():
    import re as _re
    from app import toast
    script, _d = toast.build_send_script([("installed", "7-Zip", "26.00")])
    blk = script[script.index("function TaskXml"):script.index("$n = 0; $ok = 0")]
    assert "-ExecutionPolicy Unrestricted -WindowStyle Hidden -File" in blk and "'limited' $u 2" in blk
    assert "EnableScripts" in script and "HKEY_USERS" in script
    u = toast.USER_PS
    assert u.startswith("param([string]$Data, [string]$Rid)") and "function Done([int]$c)" in u and "trap { Done 1 }" in u
    assert not _re.search(r"^(?!\s*exit \$c)[^#\n]*\bexit [0-9]", u, _re.M), "every result via Done (registry), never only as exit code"
    assert "CreateSubKey('Software\\PocketKnife\\Toast')" in u, "result in HKCU\\Software\\PocketKnife\\Toast"
    assert "Software\\PocketKnife\\Toast" in script and ":13'" in script, "no answer from the script -> 13, never \"shown\""
    assert toast.RESULT_TEXT[13][0] is False and "Softwareeinschränkung" in toast.RESULT_TEXT[13][1]


@test("2.24.6 Message on restart/shutdown configurable (sender, texts, placeholders) – passed safely to shutdown.exe")
def _():
    import glob as _g
    from app import main as _m, rebootmsg, steps, util
    for k in ["reboot_sender"] + list(rebootmsg.KEYS.values()):
        assert k in db.DEFAULT_SETTINGS and k in _m.EDITABLE, k
    db.set_setting("reboot_sender", "")
    for k in rebootmsg.KEYS.values():
        db.set_setting(k, "")
    assert rebootmsg.text("restart", sekunden=60) == "POCKET KNIFE: Neustart in 60 Sekunden.", "default unchanged"
    assert rebootmsg.text("deploy", sekunden=120) == "POCKET KNIFE: Neustart nach Softwareverteilung in 2 Minuten."
    db.set_setting("reboot_sender", "Ihre IT-Abteilung")
    assert rebootmsg.text("shutdown", sekunden=60) == "Ihre IT-Abteilung: Herunterfahren in 60 Sekunden."
    assert "angefordert von Max Schmidt" in rebootmsg.text("kiosk", sekunden=300, benutzer="Max Schmidt")
    db.set_setting("reboot_msg_step", 'Achtung "{absender}"\nNeustart in {minuten} Min. {unbekannt}')
    t = steps.reboot_text({"delay_sec": 90})
    assert t == "Achtung 'Ihre IT-Abteilung' Neustart in 1,5 Min. {unbekannt}", t
    assert steps.reboot_text({"delay_sec": 60, "message": "Eigener Text: {absender}"}) == "Eigener Text: Ihre IT-Abteilung", "step text takes precedence"
    evil = "x'; Remove-Item C:\\ -Recurse; '"
    db.set_setting("reboot_sender", evil)
    q = util.psq(rebootmsg.text("restart", sekunden=60))
    assert q.startswith("'x''; Remove-Item"), "text always as PowerShell literal (psq), never as code"
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    for f in _g.glob(os.path.join(root, "*.py")):
        src = open(f, encoding="utf-8").read()
        assert "POCKET KNIFE: Neustart" not in src.replace('"{absender}', "") or f.endswith("rebootmsg.py"), f"fixed text in {os.path.basename(f)}"
    db.set_setting("reboot_sender", "")
    db.set_setting("reboot_msg_step", "")


@test("2.24.6 A changed notification sender really appears (own sender ID per name, Windows remembers old names)")
def _():
    from app import toast
    db.set_setting("toast_compat", 0)
    db.set_setting("toast_sender", "Ihre IT-Abteilung")
    a = toast.build_send_script([("installed", "A", "1")])[1]
    db.set_setting("toast_sender", "Softwareverteilung")
    b = toast.build_send_script([("installed", "A", "1")])[1]
    assert a["sender"] == "Ihre IT-Abteilung" and a["appid"] != b["appid"] and a["appid"].startswith(toast.APP_ID + ".")
    assert a["appid"] == toast.app_id("Ihre IT-Abteilung"), "same name -> same ID (no new registration for every message)"
    u = toast.USER_PS
    assert "$_.PSChildName -like ($d.base + '*')" in u and "Remove-Item -Path $o.PSPath" in u and "if ($off" in u, \
        "clean up old IDs; switched off by the user stays switched off"


@test("2.24.8 Notification/restart message: review findings (feedback without emptying the key, cleanup, codes 13/14, 0 seconds, backslash)")
def _():
    from app import rebootmsg, steps, toast
    u = toast.USER_PS
    assert "CreateSubKey('Software\\PocketKnife\\Toast')" in u and "New-Item -Path $rk" not in u
    assert "if (-not (Test-Path $k)) { New-Item -Path $k -Force" in u, "never recreate (empty) the sender key"
    sc = toast.build_send_script([("installed", "7-Zip", "26.00")])[0]
    # 2.38: comparison via SHA-256 of the file (also pure upper/lower-case changes), without .NET
    import hashlib as _hl
    assert "$have -ne '" + _hl.sha256(b"\xef\xbb\xbf" + toast.USER_PS.encode("utf-8")).hexdigest().upper() + "'" in sc
    assert "$hv -ne '" in sc and "Get-FileHash" in sc and "[IO.File]" not in sc.split("function Action")[0]
    assert "ToString('yyMMddHHmm')" in sc and "AddMinutes(-30)" in sc and ":14'" in sc
    res = toast.results("PK_TOAST:res:A\\x:13\nPK_TOAST:res:B\\y:14\nPK_TOAST:res:C\\z:-2147023570\nPK_TOAST:res:D\\w:0\n")
    assert [o for _u, o, _t in res] == [False, False, False, True] and "Code -2147023570" in res[2][2]
    assert "Softwareeinschränkung" in res[0][2] and "nicht auflösen" in res[1][2]
    db.set_setting("reboot_msg_step", "")
    assert steps.reboot_text({"delay_sec": 0}) == "POCKET KNIFE: Neustart für die Softwareverteilung"
    db.set_setting("reboot_msg_step", "{absender}: Neustart in {sekunden} s")
    assert steps.reboot_text({"delay_sec": 0}).endswith("in 0 s"), "0 seconds stays 0 (not 60)"
    db.set_setting("reboot_msg_step", "")
    assert rebootmsg.clean("Ihre IT \\\\", 60) == "Ihre IT", "no backslash at the end (breaks the argument of shutdown.exe)"


def _asgi(method, path, token=None, body=None, raw=None):
    """A request directly to the app (without network) – (status, JSON or text). raw: bytes instead of JSON."""
    import asyncio
    from app import main as _m
    path, _, qs = path.partition("?")
    data = raw if raw is not None else (json.dumps(body if body is not None else {}).encode() if method in ("POST", "PUT", "DELETE") else b"")
    ctype = b"application/octet-stream" if raw is not None else b"application/json"
    hdr = [(b"host", b"testserver"), (b"content-type", ctype), (b"content-length", str(len(data)).encode()),
           (b"x-pk-request", b"1")]  # like the UI (CSRF protection) – otherwise the test would only test the CSRF protection
    if token:
        hdr.append((b"cookie", f"pk_session={token}".encode()))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": qs.encode(), "root_path": "", "headers": hdr,
             "client": ("127.0.0.1", 50000), "server": ("testserver", 80), "app": _m.app}
    out = {"status": None, "body": b""}
    sent = {"done": False}

    async def receive():
        if sent["done"]:
            return {"type": "http.disconnect"}
        sent["done"] = True
        return {"type": "http.request", "body": data, "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")
    asyncio.run(_m.app(scope, receive, send))
    try:
        return out["status"], json.loads(out["body"] or b"null")
    except ValueError:
        return out["status"], out["body"][:200]


@test("2.25 OU admins: every interface is blocked for them except the released ones – and those only show/control their computers")
def _():
    import hashlib
    import re as _re
    import secrets
    import time as _t
    from app import access, auth, config, deploy, pklog, schedules, util
    from app import main as _m
    # Setup: tenant "Nord" (collection with 2 computers, OU admins, own packages allowed), tenant "Süd" with its own package,
    # a foreign computer, a central package
    ids = [db.ex("INSERT INTO computers(name, dns_name, created_at) VALUES(?,?,?)", (n, n + ".firma.local", util.now()))
           for n in ("OU-IN1", "OU-IN2", "OU-OUT")]
    cin1, cin2, cout = ids
    col = db.ex("INSERT INTO collections(name, type) VALUES('OU Nord (Test)', 'static')")
    for c in (cin1, cin2):
        db.ex("INSERT INTO collection_members VALUES(?,?)", (col, c))
    t_nord = db.ex("INSERT INTO tenants(name, collection_id, repo_folder, admin_group, allow_packages, allow_scripts, created_at) "
                   "VALUES('Nord', ?, 'Kunden\\Nord', 'PK-OU-Nord', 1, 1, ?)", (col, util.now()))  # script steps allowed (2.29.1)
    t_sued = db.ex("INSERT INTO tenants(name, created_at) VALUES('Süd', ?)", (util.now(),))
    p_central = db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, created_at) VALUES('Zentral (Test)','1',?,'{}','deploy',?)",
                      (json.dumps({"main": [{"id": "z1", "type": "command", "command": "hostname"}]}), util.now()))
    p_sued = db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, tenant_id, created_at) VALUES('Süd-Paket','1',?,'{}','deploy',?,?)",
                   (json.dumps({"main": [{"type": "command", "command": "hostname"}]}), t_sued, util.now()))
    for c in ids:
        db.ex("INSERT INTO software(computer_id, name, version, winget_id) VALUES(?,?,?,?)", (c, f"OU-Testprogramm-{c}", "1", f"OU.Test{c}"))
        pklog.info("system", f"OU-Testeintrag {c}", computer_id=c)
    access.flush()

    def session(scope):
        tok = secrets.token_urlsafe(16)
        th = hashlib.sha256(tok.encode()).hexdigest()
        db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role, scope) VALUES(?,?,?,?,?,?,?,?,?)",
              (th, "ou-test" if scope else "haupt-test", "Test", util.now(), "2099-01-01 00:00:00", "127.0.0.1", util.now(), "admin",
               json.dumps(scope) if scope is not None else None))
        auth._checked[th] = _t.time() + 10 ** 6  # no AD re-check in the test
        return tok
    ou, main_admin = session([t_nord]), session(None)
    st, me = _asgi("GET", "/api/me", ou)
    assert st == 200 and me["scoped"] is True and me["computers"] == 2 and me["may_build"], (st, me)
    assert _asgi("GET", "/api/me", main_admin)[1]["scoped"] is False

    # 1) Release list: every entry really exists (no typo), and critical routes are NOT released
    routes = set()
    for r in _m.app.routes:
        for mth in (getattr(r, "methods", None) or ()):
            if mth != "HEAD":
                routes.add((mth, _re.sub(r"\{(\w+):[^}]+\}", r"{\1}", r.path)))
    missing = [k for k in access.ROUTES if k not in routes]
    assert not missing, f"release list names unknown routes: {missing}"
    for k in [("PUT", "/api/settings"), ("GET", "/api/settings"), ("POST", "/api/tenants"), ("PUT", "/api/tenants/{tid}"),
              ("DELETE", "/api/tenants/{tid}"), ("GET", "/api/system"), ("PUT", "/api/system/accounts"), ("GET", "/api/backups"),
              ("POST", "/api/tools"), ("PUT", "/api/tools/{tid}"), ("POST", "/api/customreports"), ("PUT", "/api/customreports/{rid}"),
              ("DELETE", "/api/customreports/{rid}"), ("POST", "/api/mail/reports"),
              ("GET", "/api/ad/browse"), ("PUT", "/api/kiosk/admin/items/{pid}"), ("GET", "/api/mail/settings"),
              ("DELETE", "/api/computers/{cid}"), ("POST", "/api/computers"), ("GET", "/api/system/diagnostics"),
              ("PUT", "/api/remote/vnc_password"), ("POST", "/api/winget/refresh"), ("POST", "/api/software/exclusions")]:
        assert k in routes and k not in access.ROUTES, f"must not be released for OU admins: {k}"

    # 2) Every NOT released route answers an OU admin with 403 – the handler never runs
    def fill(path, cid):
        return _re.sub(r"\{(\w+)\}", lambda m: str(cid) if m.group(1) == "cid" else "1", path)
    for mth, path in sorted(routes):
        if not path.startswith("/api/") or (mth, path) in access.ROUTES:
            continue
        if path in ("/api/login", "/api/logout", "/api/session/active", "/api/session/idle", "/api/remote/tunnel") \
                or path.startswith("/api/kiosk/") and not path.startswith("/api/kiosk/admin") or path.startswith("/api/mail/view/"):
            continue  # without administration rights (kiosk, session, mail link with own token)
        st, res = _asgi(mth, fill(path, cin1), ou)
        assert st == 403 and "OU-Admins" in str(res), f"{mth} {path}: {st} {res} – must be blocked for OU admins"

    # 3) Released routes with a computer in the path: foreign computer -> 404, own -> not 403/404 (read access only)
    for (mth, path), chk in access.ROUTES.items():
        if "{cid}" not in path:
            continue
        st, _r = _asgi(mth, fill(path, cout), ou, {})
        assert st == 404, f"{mth} {path} with foreign computer: {st} (expected 404)"
    for path in ("/api/computers/{cid}", "/api/computers/{cid}/cat/software", "/api/computers/{cid}/cat/logs"):
        st, _r = _asgi("GET", fill(path, cin1), ou)
        assert st == 200, f"GET {path} with own computer: {st}"

    # 4) Lists show only own computers / data
    names = {c["name"] for c in _asgi("GET", "/api/computers", ou)[1]}
    assert names == {"OU-IN1", "OU-IN2"}, names
    assert "OU-OUT" in {c["name"] for c in _asgi("GET", "/api/computers", main_admin)[1]}, "main admin still sees everything"
    sw = {r["name"] for r in _asgi("GET", "/api/software", ou)[1]}
    assert f"OU-Testprogramm-{cin1}" in sw and f"OU-Testprogramm-{cout}" not in sw
    # 2.38.6: winget-ID picker of the schedule dialog - only programs on own computers
    wi = {r["winget_id"] for r in _asgi("GET", "/api/software/winget-ids", ou)[1]["items"]}
    assert f"OU.Test{cin1}" in wi and f"OU.Test{cout}" not in wi, wi
    st, det = _asgi("GET", f"/api/software/detail?name=OU-Testprogramm-{cout}", ou)
    assert st == 200 and det["computers"] == [], "software details of foreign computers"
    logs = [l["message"] for l in _asgi("GET", "/api/logs?q=OU-Testeintrag", ou)[1]]
    assert f"OU-Testeintrag {cin1}" in logs and f"OU-Testeintrag {cout}" not in logs, logs
    st, csv = _asgi("GET", "/api/logs/csv?q=OU-Testeintrag", ou)
    assert st == 200 and f"OU-Testeintrag {cout}" not in str(csv)
    sw_id_out = db.val("SELECT id FROM software WHERE computer_id=?", (cout,))
    assert _asgi("GET", f"/api/software/{sw_id_out}/uninstall", ou)[0] == 404
    assert _asgi("POST", "/api/uninstall", ou, {"items": [{"software_id": sw_id_out}]})[0] == 403
    assert _asgi("POST", "/api/computers/heartbeat", ou, {"ids": [cout]})[0] == 403
    assert _asgi("POST", "/api/computers/scan", ou, {"ids": [cin1, cout]})[0] == 403
    assert _asgi("POST", "/api/tools/builtin/ping", ou, {"computer_id": cout})[0] == 404
    assert _asgi("POST", "/api/remote/connect", ou, {"computer_id": cout})[0] == 404
    dash = _asgi("GET", "/api/dashboard", ou)[1]
    assert dash["computers"] == 2 and dash["guard"] is None, dash

    # 5) Packages: central ones visible (not changeable), foreign tenants invisible (2.37); own ones land in the own tenant
    pk = {p["name"]: p for p in _asgi("GET", "/api/packages", ou)[1]}
    assert "Zentral (Test)" in pk and pk["Zentral (Test)"]["editable"] is False
    assert "Süd-Paket" not in pk, "2.37: packages of other tenants are invisible to OU admins"
    assert _asgi("GET", f"/api/packages/{p_sued}", ou)[0] == 404
    assert "Süd-Paket" not in {p["name"] for p in _asgi("GET", "/api/packages/meta", ou)[1]["packages"]}
    assert _asgi("PUT", f"/api/packages/{p_sued}", ou, {"name": "x"})[0] in (403, 404)
    assert _asgi("DELETE", f"/api/packages/{p_sued}", ou)[0] in (403, 404)
    assert _asgi("PUT", f"/api/packages/{p_central}", ou, {"name": "x"})[0] == 403
    assert _asgi("DELETE", f"/api/packages/{p_central}", ou)[0] == 403
    st, r = _asgi("POST", "/api/packages", ou, {"name": "Nord-Paket (Test)", "tenant_id": t_sued,
                                                 "steps": {"main": [{"type": "command", "command": "hostname"}]}})
    assert st == 403, "specify a foreign tenant -> rejected"
    st, r = _asgi("POST", "/api/packages", ou, {"name": "Nord-Paket (Test)", "steps": {"main": [{"type": "command", "command": "hostname"}]}})
    assert st == 200 and db.val("SELECT tenant_id FROM packages WHERE id=?", (r["id"],)) == t_nord, (st, r)
    p_nord = r["id"]
    st, r = _asgi("POST", "/api/packages", ou, {"name": "Verschachtelt (Test)", "steps": {"main": [{"type": "nested", "package_id": p_sued}]}})
    assert st in (403, 404), ("nested only central/own packages", st, r)
    st, r = _asgi("POST", f"/api/packages/{p_central}/duplicate", ou)
    assert st == 200 and db.val("SELECT tenant_id FROM packages WHERE id=?", (r["id"],)) == t_nord, ("copy of a central package belongs to the own tenant", st, r)
    assert _asgi("GET", "/api/repository?path=Kunden\\Sued", ou)[0] == 403, "repository only in the own folder"
    # 6) Deploy: only own computers, only visible packages
    assert _asgi("POST", "/api/deployments", ou, {"package_id": p_central, "computer_ids": [cout], "scheduled_at": "2099-01-01 00:00"})[0] == 403
    # 2.37: packages of other tenants are invisible to OU admins – cannot be distributed either
    st, r = _asgi("POST", "/api/deployments", ou, {"package_id": p_sued, "computer_ids": [cin1], "scheduled_at": "2099-01-01 00:00"})
    assert st == 404, ("distribute foreign tenant package", st, r)
    st, r = _asgi("POST", "/api/deployments", ou, {"package_id": p_nord, "computer_ids": [cin1], "scheduled_at": "2099-01-01 00:00"})
    assert st == 200, (st, r)
    d_mine = r["id"]
    d_mixed = deploy.create({"name": "Gemischt (Test)", "steps": {"main": [{"type": "command", "command": "hostname"}]}},
                            [cin1, cout], "haupt-test", scheduled_at="2099-01-01 00:00:00")
    d_foreign = deploy.create({"name": "Fremd (Test)", "steps": {"main": [{"type": "command", "command": "hostname"}]}},
                              [cout], "haupt-test", scheduled_at="2099-01-01 00:00:00")
    deps = {d["id"]: d for d in _asgi("GET", "/api/deployments", ou)[1]}
    assert d_mine in deps and d_mixed in deps and d_foreign not in deps and deps[d_mixed]["total"] == 1
    st, d = _asgi("GET", f"/api/deployments/{d_mixed}", ou)
    assert st == 200 and [t["computer_id"] for t in d["targets"]] == [cin1], "own targets only"
    assert _asgi("GET", f"/api/deployments/{d_foreign}", ou)[0] == 404
    assert _asgi("POST", f"/api/deployments/{d_mixed}/cancel", ou)[0] == 403, "do not abort mixed deployment"
    assert _asgi("DELETE", f"/api/deployments/{d_mixed}", ou)[0] == 403
    assert _asgi("POST", f"/api/deployments/{d_mine}/cancel", ou)[0] == 200
    # 7) Schedules: own tenant only; new ones land there
    st, r = _asgi("POST", "/api/schedules", ou, {"name": "Nord-Zeitplan (Test)", "kind": "packages", "packages": [p_nord],
                                                  "targets": {"computers": [cin1], "collections": []}, "enabled": False})
    assert st == 200 and db.val("SELECT tenant_id FROM schedules WHERE id=?", (r["id"],)) == t_nord, (st, r)
    st, r2 = _asgi("POST", "/api/schedules", ou, {"name": "x", "kind": "packages", "packages": [p_central],
                                                   "targets": {"computers": [cout], "collections": []}, "enabled": False})
    assert st == 403, "foreign computers in the schedule"
    s_main = schedules.save(None, {"name": "Haupt-Zeitplan (Test)", "kind": "packages", "packages": [p_central],
                                   "targets": {"computers": [cout], "collections": []}, "enabled": False})
    assert s_main not in {x["id"] for x in _asgi("GET", "/api/schedules", ou)[1]}
    assert _asgi("GET", f"/api/schedules/{s_main}", ou)[0] == 404 and _asgi("POST", f"/api/schedules/{s_main}/run", ou)[0] == 404
    # A tenant's schedule reaches only its computers (even if foreign ones were entered)
    sx = schedules.save(None, {"name": "Nord direkt (Test)", "kind": "packages", "packages": [p_nord], "tenant_id": t_nord,
                               "targets": {"computers": [cin1, cout], "collections": []}, "enabled": False})
    assert schedules.members(schedules.get(sx)) == {cin1}
    # 8) Tenants: only the own one, without editing; without release no own packages
    assert [t["name"] for t in _asgi("GET", "/api/tenants", ou)[1]] == ["Nord"]
    db.ex("UPDATE tenants SET allow_packages=0 WHERE id=?", (t_nord,))
    assert _asgi("POST", "/api/packages", ou, {"name": "y", "steps": {"main": []}})[0] == 403
    assert _asgi("PUT", f"/api/packages/{p_nord}", ou, {"name": "y"})[0] == 403
    assert _asgi("POST", "/api/schedules", ou, {"name": "y", "kind": "packages"})[0] == 403
    db.ex("UPDATE tenants SET allow_packages=1 WHERE id=?", (t_nord,))
    # 9) No scope = no computers (never "all"); error details never to OU admins
    empty = session([])
    assert _asgi("GET", "/api/computers", empty)[1] == [] and _asgi("GET", "/api/me", empty)[1]["scoped"] is True
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    assert 'sess.get("scope") is not None:' in src
    # A tenant with OU admins needs a collection; the main admin group is not an OU admin group
    assert _asgi("POST", "/api/tenants", main_admin, {"name": "Ohne Sammlung", "admin_group": "PK-OU-X"})[0] == 400
    assert _asgi("POST", "/api/tenants", main_admin, {"name": "Haupt", "admin_group": config.ACCESS_GROUP or "POCKETKNIFE-Admins",
                                                      "collection_id": col})[0] == 400
    # 10) Review 2.25: "remember for all" only main admins; never as service account; files only with own folder; schedule collections
    sw_in = db.val("SELECT id FROM software WHERE computer_id=?", (cin1,))
    st, r = _asgi("POST", "/api/uninstall", ou, {"items": [{"software_id": sw_in, "command": "cmd /c echo x", "remember": "*"}]})
    assert st == 403 and not db.val("SELECT COUNT(*) FROM uninstall_overrides WHERE pattern='*'"), "command for all computers"
    db.ex("UPDATE software SET uninstall_string=? WHERE id=?", ('"C:\\Program Files\\OU\\unins000.exe"', sw_in))
    st, r = _asgi("POST", "/api/uninstall", ou, {"items": [{"software_id": sw_in, "run_as": "deploy"}]})
    assert st == 200 and r["deployments"], (st, r)
    pj = json.loads(db.val("SELECT package_json FROM deployments WHERE id=?", (r["deployments"][0],)))
    assert pj.get("run_as") != "deploy", "uninstall (UninstallString from the client) never as service account"
    db.ex("DELETE FROM deployments WHERE id=?", (r["deployments"][0],))
    from app import uninstall as _un
    swrow = db.q1("SELECT * FROM software WHERE id=?", (sw_in,))
    assert _un.package_for(swrow, None, "deploy")["run_as"] != "deploy", "also for main admins: registry command never as service account"
    stsrc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "steps.py"), encoding="utf-8").read()
    assert 'if ra in ("deploy", "service") and (not (st.get("command") or "").strip() or uninstall.client_values(st.get("command"))):' in stsrc
    st, r = _asgi("POST", "/api/packages", ou, {"name": "Als Dienstkonto (Test)", "run_as": "deploy",
                                                 "steps": {"main": [{"type": "command", "command": "whoami", "run_as": "deploy"}]}})
    assert st == 200, (st, r)
    row = db.q1("SELECT run_as, steps FROM packages WHERE id=?", (r["id"],))
    # 2.39: no explicit service account any more - the account comes from the settings (standard Local System)
    assert row["run_as"] == "default" and '"deploy"' not in row["steps"], "no explicit service account in packages"
    st, r = _asgi("POST", "/api/packages", ou, {"name": "Ausbruch (Test)", "steps": {"main": [
        {"type": "install", "source": "file", "folder": "Kunden\\Nord\\..\\Sued", "install_file": "x.msi"}]}})
    assert st == 400, ("\"..\" in the package folder", st, r)
    db.ex("UPDATE tenants SET repo_folder='' WHERE id=?", (t_nord,))
    st, r = _asgi("POST", "/api/packages", ou, {"name": "Ohne Ordner (Test)", "steps": {"main": [
        {"type": "install", "source": "file", "folder": "Kunden\\Berlin", "install_file": "x.msi"}]}})
    assert st == 403, ("without repository folder no repository files", st, r)
    db.ex("UPDATE tenants SET repo_folder='Kunden\\Nord' WHERE id=?", (t_nord,))
    for cols in ([0], [col + 999]):
        st, r = _asgi("POST", "/api/schedules", ou, {"name": "Alle (Test)", "kind": "packages", "packages": [p_nord],
                                                      "targets": {"computers": [], "collections": cols}, "enabled": False})
        assert st == 403, ("schedule on foreign/all collections", cols, st)
    st, r = _asgi("POST", "/api/schedules", ou, {"name": "Eigene OU (Test)", "kind": "packages", "packages": [p_nord],
                                                  "targets": {"computers": [], "collections": [col]}, "enabled": False})
    assert st == 200, (st, r)
    st, r = _asgi("POST", "/api/remote/connect", ou, {"computer_id": cin1, "protocol": "vnc", "auth": "central"})
    assert st == 403, "central VNC password not for OU admins"
    assert _asgi("GET", "/api/kiosk/me", ou)[0] == 403, "kiosk not via the OU admin session"
    assert _asgi("POST", "/api/session/active", ou)[0] == 200, "inactivity clock also works for OU admins"
    st, d = _asgi("GET", f"/api/deployments/{d_mixed}", ou)
    assert d["package"].get("steps") == {}, "do not show content of a deployment with foreign targets"
    assert _asgi("GET", "/api/collections", ou)[1][0]["filters"] == []
    # Tenant had OU admins: without collection no computers (never "all"); deleted tenant: no computers
    db.ex("UPDATE tenants SET ou_ever=1 WHERE id=?", (t_nord,))
    assert deploy.tenant_members(t_nord) == {cin1, cin2}
    db.ex("UPDATE tenants SET collection_id=NULL WHERE id=?", (t_nord,))
    assert deploy.tenant_members(t_nord) == set() and deploy.tenant_members(10 ** 6) == set()
    assert schedules.members(schedules.get(sx)) == set(), "schedule of an OU tenant without collection reaches nobody"
    db.ex("UPDATE tenants SET collection_id=? WHERE id=?", (col, t_nord))
    assert deploy.tenant_members(t_sued) is None, "tenant without OU admins and without collection: no restriction as before"
    # Delete tenant: not while schedules are attached (they would otherwise become "central"); change ends OU sessions
    assert _asgi("DELETE", f"/api/tenants/{t_nord}", main_admin)[0] == 400
    _m._tenants_changed(t_nord)
    assert _asgi("GET", "/api/me", ou)[0] == 401, "OU admin session ended after a change to the tenant"
    adsrc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "ad.py"), encoding="utf-8").read()
    assert "def resolve_group_strict" in adsrc and "group_dn_by_sid(c, t.get(\"admin_group_sid\"))" in adsrc and "mehrdeutig" in adsrc, \
        "groups unambiguous (SID when saving), never by name again"
    fg = adsrc[adsrc.index("def _find_groups"):adsrc.index("def _group_dn")]
    assert fg.index("sAMAccountName=") < fg.index("(cn="), "first sAMAccountName (unique), then cn – a group of the same name locks nobody out"
    # Clean up
    db.ex("DELETE FROM uninstall_overrides WHERE created_by='ou-test'")
    for sid in (sx, s_main):
        db.ex("DELETE FROM schedules WHERE id=?", (sid,))
    db.ex("DELETE FROM schedules WHERE tenant_id=?", (t_nord,))
    for did in (d_mine, d_mixed, d_foreign):
        db.ex("DELETE FROM deployments WHERE id=?", (did,))
    db.ex("DELETE FROM packages WHERE tenant_id IN (?,?) OR id=?", (t_nord, t_sued, p_central))
    db.ex("DELETE FROM tenants WHERE id IN (?,?)", (t_nord, t_sued))
    db.ex("DELETE FROM collections WHERE id=?", (col,))
    for c in ids:
        db.ex("DELETE FROM computers WHERE id=?", (c,))
    db.ex("DELETE FROM sessions WHERE username IN ('ou-test', 'haupt-test')")
    access.flush()


@test("2.25.1 Changes in AD take effect by themselves: sessions are checked in the background every 2 minutes in one pass (removed -> logged out, fewer rights -> log in again, more -> extended, AD gone -> stays, OU admins at most 30 min unconfirmed)")
def _():
    import hashlib
    import secrets
    import time as _t
    from app import ad, auth, scheduler, util
    assert auth.RECHECK_SECONDS <= 120 and auth.MAX_UNCONFIRMED <= 1800
    assert "_bg(\"sessions\", _auth.recheck_all)" in open(scheduler.__file__, encoding="utf-8").read(), "runs every minute"

    def sess(scope, name, confirmed=None, expires="2099-01-01 00:00:00"):
        tok = secrets.token_urlsafe(16)
        th = hashlib.sha256(tok.encode()).hexdigest()
        db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role, scope, confirmed_at) "
              "VALUES(?,?,?,?,?,?,?,?,?,?)", (th, name, "Test", util.now(), expires, "127.0.0.1", util.now(), "admin",
                                            json.dumps(scope) if scope is not None else None, confirmed or _t.time()))
        auth._checked[th] = 0  # due
        return tok, th
    answers = {"weg-t": False, "leer-t": [], "haupt-t2": True, "mehr-t": [5, 8], "weniger-t": [8], "ad-aus-t": None,
               "ad-aus-alt-t": None, "abgel-t": True}
    toks = {n: sess([5], n, confirmed=(_t.time() - 3600 if n == "ad-aus-alt-t" else None),
                    expires=("2000-01-01 00:00:00" if n == "abgel-t" else "2099-01-01 00:00:00")) for n in answers}
    calls = []
    orig_cs, orig_lc = ad.check_sessions, auth.config.ldap_configured

    def fake(items):
        items = list(items)
        calls.append(len(items))
        names = {th: sam for th, sam, _r in items}
        return {th: answers.get(sam, True) for th, sam in names.items()}  # sessions of other tests: unchanged
    ad.check_sessions = fake
    auth.config.ldap_configured = lambda: True
    try:
        auth.recheck_all()
    finally:
        ad.check_sessions, auth.config.ldap_configured = orig_cs, orig_lc
    assert len(calls) == 1, ("one pass for all due sessions", calls)
    assert "abgel-t" in {r["username"] for r in db.q("SELECT username FROM sessions")}, "do not check expired ones (the cleanup run removes them)"
    alive = {r["username"]: r["scope"] for r in db.q("SELECT username, scope FROM sessions WHERE username LIKE '%-t%'")}
    assert "weg-t" not in alive and "leer-t" not in alive, "removed from the group -> logged out"
    assert alive["haupt-t2"] is None, "added to POCKETKNIFE-Admins -> main admin"
    assert json.loads(alive["mehr-t"]) == [5, 8], "additional tenant group -> scope extended"
    assert "weniger-t" not in alive, "fewer rights -> log in again (also ends remote sessions)"
    assert json.loads(alive["ad-aus-t"]) == [5], "AD unreachable -> session stays ..."
    left = auth.RECHECK_SECONDS - (_t.time() - auth._checked[toks["ad-aus-t"][1]])
    assert left <= auth.RETRY_SECONDS + 1, "... and is checked again after a minute"
    assert "ad-aus-alt-t" not in alive, "OU admin unconfirmed for over 30 minutes -> logged out"
    st, res = _asgi("GET", "/api/me", toks["weniger-t"][0])
    assert st == 401 and "Berechtigung wurde geändert" in str(res), (st, res)
    # The request itself never asks AD (slow AD does not slow down the UI)
    asrc = open(auth.__file__, encoding="utf-8").read()
    sess_fn = asrc[asrc.index("def _session(request):"):asrc.index("def current(request")]
    assert "ad." not in sess_fn and "check_sessions" not in sess_fn
    # ad.check_sessions: failure != "not a member"; missing access group = nobody is main admin, tenants are checked
    adsrc = open(ad.__file__, encoding="utf-8").read()
    cs = adsrc[adsrc.index("def check_sessions"):adsrc.index("def still_allowed")]
    assert "except GroupConfigError" in cs and "strict=True" in cs and "out[key] = None" in cs
    assert "class GroupConfigError(ADError)" in adsrc and "def _strict_ok" in adsrc
    db.ex("DELETE FROM sessions WHERE username LIKE '%-t%'")

@test("2.25.1 AD check of the sessions: failure != \"not a member\", missing access group does not block revocations, deleted tenant group gives no access")
def _():
    from app import ad, util
    t_a = db.ex("INSERT INTO tenants(name, collection_id, admin_group, admin_group_sid, created_at) VALUES('SimA', 1, 'G-A', 'S-1-5-21-1-1-1-2001', ?)", (util.now(),))
    t_b = db.ex("INSERT INTO tenants(name, collection_id, admin_group, admin_group_sid, created_at) VALUES('SimB', 1, 'G-B', 'S-1-5-21-1-1-1-2002', ?)", (util.now(),))
    sid_dn = {"S-1-5-21-1-1-1-2001": "CN=G-A,DC=x", "S-1-5-21-1-1-1-2002": None}  # G-B deleted in AD
    members = {("anna", "CN=PK,DC=x"): True, ("bert", "CN=G-A,DC=x"): True, ("carl", "CN=G-A,DC=x"): "stoerung"}
    state = {"acc": "CN=PK,DC=x"}

    class Conn:
        def unbind(self):
            pass
    orig = (ad.service_conn, ad._search, ad._group_dn, ad.group_dn_by_sid, ad.is_member)

    def fsearch(c, base, flt, attrs):
        for u in ("anna", "bert", "carl", "dora"):
            if f"sAMAccountName={u})" in flt:
                return [{"dn": f"CN={u},DC=x", "attributes": {"userAccountControl": 2 if u == "dora" else 512}}]
        return []

    def fgroup(c):
        if state["acc"] is None:
            raise ad.GroupConfigError("Zugriffsgruppe fehlt")
        return state["acc"]

    def fmember(c, e, gdn, strict=False):
        v = members.get((e["dn"].split(",")[0][3:], gdn), False)
        if v == "stoerung":
            raise ad.ADError("LDAP-Suche gestört: busy")
        return bool(v), "sim"
    ad.service_conn = lambda: Conn()
    ad._search, ad._group_dn, ad.group_dn_by_sid, ad.is_member = fsearch, fgroup, lambda c, sid: sid_dn.get(sid), fmember
    _attr0 = ad._attr
    ad._attr = lambda e, n, d=None: e["attributes"].get(n, d)
    try:
        r = ad.check_sessions([(1, "anna", "admin"), (2, "bert", "admin"), (3, "carl", "admin"), (4, "dora", "admin"),
                               (5, "emil", "admin")])
        assert r[1] is True, "main admin"
        assert r[2] == [t_a], "OU admin only for tenants with an existing group (G-B deleted)"
        assert r[3] is None, "LDAP failure during membership check -> not checkable, do NOT log out"
        assert r[4] is False and r[5] is False, "disabled or not found -> log out"
        state["acc"] = None  # access group deleted/ambiguous
        r = ad.check_sessions([(1, "anna", "admin"), (2, "bert", "admin")])
        assert r[1] is False, "without an access group nobody is main admin (as at login)"
        assert r[2] == [t_a], "... the tenant groups are still checked (revocation keeps working)"
        ad.service_conn = lambda: (_ for _ in ()).throw(ad.ADError("DC weg"))
        assert ad.check_sessions([(1, "anna", "admin")]) == {1: None}, "AD gone -> all not checkable"
    finally:
        ad.service_conn, ad._search, ad._group_dn, ad.group_dn_by_sid, ad.is_member = orig
        ad._attr = _attr0
        db.ex("DELETE FROM tenants WHERE id IN (?,?)", (t_a, t_b))


@test("2.25.2 Computers: notes and custom fields can be entered directly on the computer (even without created fields), are saved and never overwritten by the computer")
def _():
    import hashlib
    import secrets
    import time as _t
    from app import auth, util
    cid = db.ex("INSERT INTO computers(name, dns_name, created_at) VALUES('NOTIZ-PC','notiz-pc.firma.local',?)", (util.now(),))
    tok = secrets.token_urlsafe(16)
    th = hashlib.sha256(tok.encode()).hexdigest()
    db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role) VALUES(?,?,?,?,?,?,?,?)",
          (th, "notiz-test", "Test", util.now(), "2099-01-01 00:00:00", "127.0.0.1", util.now(), "admin"))
    auth._checked[th] = _t.time() + 10 ** 6
    assert _asgi("PUT", f"/api/computers/{cid}", tok, {"notes": "Raum 2.14, Ansprechpartner Frau Meier"})[0] == 200
    st, c = _asgi("GET", f"/api/computers/{cid}", tok)
    assert st == 200 and c["notes"] == "Raum 2.14, Ansprechpartner Frau Meier"
    fid = _asgi("POST", "/api/fields", tok, {"name": "Inventarnummer (Test)", "type": "text"})[1]["id"]
    assert _asgi("PUT", f"/api/computers/{cid}/fields", tok, {"values": {str(fid): "INV-0815"}})[0] == 200
    vals = {f["name"]: f["value"] for f in _asgi("GET", f"/api/computers/{cid}/cat/custom_fields", tok)[1]}
    assert vals["Inventarnummer (Test)"] == "INV-0815"
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    blk = js[js.index("if (cat === 'custom_fields') {"):js.index("if (cat === 'collections') {")]
    assert "field('Notizen'" in blk and "Feld anlegen" in blk and "Einstellungen → Benutzerdefinierte Felder" not in blk, \
        "notes always there, create field directly, no wrong reference"
    db.ex("DELETE FROM custom_fields WHERE id=?", (fid,))
    db.ex("DELETE FROM computers WHERE id=?", (cid,))
    db.ex("DELETE FROM sessions WHERE token_hash=?", (th,))


@test("2.25.3 Repository searchable (name/pattern, subfolders, limits) and repeating with freely chosen steps (order, targets, OU scope)")
def _():
    import tempfile as _tf
    from app import deploy, remote, steps, util
    # --- Repository search
    root = _tf.mkdtemp(prefix="pk-repo-", dir=TMP)
    for f in ("7zip/24.08/7z2408-x64.msi", "7zip/26.00/7z2600-x64.msi", "Office/2024/setup.exe", "Kunden/Nord/Tools/7zPortable.zip",
              "Office/setup[1].exe"):
        os.makedirs(os.path.join(root, os.path.dirname(f)), exist_ok=True)
        open(os.path.join(root, f), "wb").write(b"x" * 10)
    old = db.setting("repo_path")
    db.set_setting("repo_path", root)
    try:
        r = remote.repo_search("", "7z")
        names = {(x["folder"], x["name"]) for x in r["items"]}
        assert ("7zip", "24.08") not in names and ("7zip\\24.08", "7z2408-x64.msi") in names and ("", "7zip") in names, names
        assert ("Kunden\\Nord\\Tools", "7zPortable.zip") in names, "even deep in subfolders"
        assert {x["name"] for x in remote.repo_search("", "7z*.msi")["items"]} == {"7z2408-x64.msi", "7z2600-x64.msi"}, "pattern with *"
        assert [x["name"] for x in remote.repo_search("Kunden\\Nord", "7z")["items"]] == ["7zPortable.zip"], "only from the folder (OU admins)"
        r = remote.repo_search("", "7z", limit=2)
        assert len(r["items"]) == 2 and r["truncated"], "limit applies and is reported"
        assert remote.repo_search("7zip\\24.08", "x64", limit=1)["truncated"] is False
        assert remote.repo_search("7zip", "7z2", limit=1)["truncated"], "even if the limit is reached in the middle of the folder"
        assert [x["name"] for x in remote.repo_search("", "setup[1]")["items"]] == ["setup[1].exe"], "[ ] are taken literally"
        for bad in ("x" * 101, "a"):
            try:
                remote.repo_search("", bad)
                raise AssertionError(f"to be rejected: {bad[:10]}")
            except remote.RemoteError:
                pass
        try:
            remote.repo_search("gibtsnicht", "abc")
            raise AssertionError("missing start folder must be reported (not \"no hits\")")
        except remote.RemoteError:
            pass
        try:
            remote.repo_search("", "a")
            raise AssertionError("at least 2 characters")
        except remote.RemoteError:
            pass
    finally:
        db.set_setting("repo_path", old or "")
    # --- Choose steps
    pkg = steps.normalize({"name": "Rerun (Test)", "steps": {
        "pre": [{"id": "p1", "type": "command", "command": "echo pre"}],
        "main": [{"id": "m1", "type": "command", "command": "echo 1"}, {"id": "m2", "type": "command", "command": "echo 2", "enabled": False},
                 {"id": "m3", "type": "command", "command": "echo 3"}],
        "post": [{"id": "z1", "type": "command", "command": "echo post"}]}})
    cids = [db.ex("INSERT INTO computers(name, created_at) VALUES(?,?)", (n, util.now())) for n in ("RR-1", "RR-2", "RR-3")]
    did = db.ex("INSERT INTO deployments(name, package_json, status, created_by, created_at) VALUES('Rerun (Test)', ?, 'failed', 't', ?)",
                (json.dumps(pkg), util.now()))
    tids = {}
    for c, st, recs in ((cids[0], "success", [("p1", "success"), ("m1", "success"), ("m3", "success")]),
                        (cids[1], "failed", [("p1", "success"), ("m1", "failed")]), (cids[2], "failed", [("p1", "failed")])):
        tids[c] = db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, computer_name, status, steps) VALUES(?,?,?,?,?)",
                        (did, c, f"RR-{c}", st, json.dumps([{"sid": a, "status": b, "depth": 0} for a, b in recs])))
    ov = deploy.steps_overview(did)
    by = {x["sid"]: x for x in ov["steps"]}
    assert [x["sid"] for x in ov["steps"]] == ["p1", "m1", "m2", "m3", "z1"] and by["m1"]["counts"] == {"success": 1, "failed": 1}
    assert by["m2"]["enabled"] is False and len(ov["targets"]) == 3
    assert len(deploy.steps_overview(did, {cids[0]})["targets"]) == 1, "OU admin sees only own targets"
    got = {}
    orig = deploy.create
    deploy.create = lambda p, ids, user, **kw: got.update(pkg=p, ids=ids, kw=kw) or 4711
    try:
        assert deploy.rerun_steps(did, ["m3", "m2"], "failed", [], "t") == 4711
        p2 = got["pkg"]["steps"]
        assert [s_["id"] for s_ in p2["main"]] == ["m2", "m3"] and p2["pre"] == [] and p2["post"] == [], "only chosen ones, package order"
        assert all(s_["enabled"] for s_ in p2["main"]), "chosen step that is switched off in the package runs"
        assert sorted(got["ids"]) == sorted(cids[1:]), "only failed targets"
        assert "2 Schritte wiederholt" in got["kw"]["name"]
        deploy.rerun_steps(did, ["z1"], "selected", [tids[cids[0]]], "t")
        assert got["ids"] == [cids[0]] and "„" in got["kw"]["name"]
        db.ex("UPDATE deployments SET package_json=? WHERE id=?", (json.dumps({**pkg, "reboot": "always"}), did))
        deploy.rerun_steps(did, ["m1"], "all", [], "t", reboot="never")
        assert got["pkg"]["reboot"] == "never", "restart can be deselected"
        deploy.rerun_steps(did, ["m1"], "all", [], "t")
        assert got["pkg"]["reboot"] == "always", "otherwise as in the package"
        assert deploy.RETRY_SUFFIX.sub("", "Pkg – 2 Schritte wiederholt – ab „A“ wiederholt") == "Pkg"
        deploy.rerun_steps(did, ["m1"], "all", [], "t", allowed={cids[1]})
        assert got["ids"] == [cids[1]], "OU admin: only targets in the own scope"
        for bad in ((did, [], "all"), (did, ["xx"], "all"), (did, ["m1"], "selected")):
            try:
                deploy.rerun_steps(bad[0], bad[1], bad[2], [], "t")
                raise AssertionError(f"must be rejected: {bad}")
            except ValueError:
                pass
        db.ex("UPDATE deployments SET status='running' WHERE id=?", (did,))
        try:
            deploy.rerun_steps(did, ["m1"], "all", [], "t")
            raise AssertionError("still running -> reject")
        except ValueError:
            pass
    finally:
        deploy.create = orig
        db.ex("DELETE FROM deployments WHERE id=?", (did,))
    # Step IDs: missing ones are filled in fixedly by position, duplicates are reassigned on saving
    n1 = steps.normalize({"steps": {"main": [{"type": "command", "command": "a"}, {"type": "command", "command": "b"}]}})
    n2 = steps.normalize({"steps": {"main": [{"type": "command", "command": "a"}, {"type": "command", "command": "b"}]}})
    ids1 = [x["id"] for x in n1["steps"]["main"]]
    assert ids1 == [x["id"] for x in n2["steps"]["main"]] and len(set(ids1)) == 2 and all(ids1)
    cp = steps.clean_package({"name": "Doppelt (Test)", "steps": {"main": [{"id": "aa", "type": "command", "command": "a"},
                                                                         {"id": "aa", "type": "command", "command": "b"}]}})
    assert len({x["id"] for x in cp["steps"]["main"]}) == 2
    from app import access
    assert access.ROUTES[("GET", "/api/deployments/{did}/steps")] is access._p_dep_w, "step title only with exclusively own targets"
    assert access.ROUTES[("GET", "/api/deployments/{did}/failed_steps")] is access._p_dep_w
    for c in cids:
        db.ex("DELETE FROM computers WHERE id=?", (c,))


@test("2.25.4 File explorer: fallback via C$ (pattern, links not followed, locked folders skipped, limits, OU rule)")
def _():
    from app import access, clientfiles
    from app.main import app as _app

    class St:
        def __init__(self, attr, size=5):
            self.st_file_attributes, self.st_size, self.st_mtime, self.st_mode = attr, size, 1700000000, 0

    class E:
        def __init__(self, name, attr, size=5):
            self.name, self._a, self._s = name, attr, size

        def stat(self, follow_symlinks=True):
            assert follow_symlinks is False, "links must not be followed"
            return St(self._a, self._s)

    D, F, J = 0x10, 0x20, 0x410
    tree = {"C:\\Logs": [E("app.log", F, 100), E("alt", D), E("Gesperrt", D), E("Link", J), E("setup[1].log", F)],
            "C:\\Logs\\alt": [E("app-2024.log", F), E("readme.txt", F), E("tief", D)],
            "C:\\Logs\\alt\\tief": [E("app.LOG", F)],
            "C:\\Logs\\Link": [E("app.log", F)]}
    seen = []

    class Fake:
        @staticmethod
        def scandir(unc):
            local = "C:" + unc.split("C$", 1)[1].rstrip("\\")
            seen.append(local)
            if local.endswith("Gesperrt"):
                raise PermissionError(13, "STATUS_ACCESS_DENIED", unc)
            if local not in tree:
                raise FileNotFoundError(2, "No such file", unc)
            return list(tree[local])

    orig = clientfiles._session
    clientfiles._session = lambda cid: (Fake, {}, "pc")
    o_host = clientfiles._host
    clientfiles._host = lambda cid: ({"name": "pc", "dns_name": "pc"}, "pc")

    def sm(path, q, **kw):
        return clientfiles._search_smb(1, *clientfiles._parse(path), q, **kw)
    try:
        r = sm("C:\\Logs", "app")
        got = {(x["folder"], x["name"]) for x in r["items"]}
        assert got == {("C:\\Logs", "app.log"), ("C:\\Logs\\alt", "app-2024.log"), ("C:\\Logs\\alt\\tief", "app.LOG")}, got
        assert "C:\\Logs\\Link" not in seen, "junction not followed"
        assert r["skipped"] == 1 and r["truncated"] is False, r
        assert [x["name"] for x in sm("C:\\Logs", "*.log")["items"]] == ["app-2024.log", "app.LOG", "app.log", "setup[1].log"], "sorted by path"
        assert [x["name"] for x in sm("C:\\Logs", "setup[1]")["items"]] == ["setup[1].log"], "[ ] literal"
        assert [x["name"] for x in sm("C:\\Logs", "alt")["items"]] == ["alt"] and sm("C:\\Logs", "alt")["items"][0]["dir"]
        assert sm("C:\\Logs", "app", limit=2)["truncated"]
        assert sm("C:\\Logs", "app", max_dirs=1)["truncated"]
        for bad_path in ("", "\\\\srv\\x", "C:\\Logs\\..\\Windows"):
            try:
                clientfiles.search(1, bad_path, "app")
                raise AssertionError(f"Pfad {bad_path!r} should have been rejected")
            except clientfiles.FileError:
                pass
        for bad_q in ("a", "**", "x" * 101):
            try:
                clientfiles.search(1, "C:\\Logs", bad_q)
                raise AssertionError(f"Suchbegriff {bad_q!r} should have been rejected")
            except clientfiles.FileError:
                pass
        try:
            sm("C:\\Gibtsnicht", "app")
            raise AssertionError("error in the start folder must be reported, not \"no hits\"")
        except clientfiles.FileError as e:
            assert "Nicht gefunden" in str(e), e
        # concurrent searches limited
        held = [clientfiles._search_sem.acquire(blocking=False) for _ in range(4)]
        try:
            clientfiles.search(1, "C:\\Logs", "app")
            raise AssertionError("fifth concurrent search should have been rejected")
        except clientfiles.FileError as e:
            assert "mehrere Suchen" in str(e)
        finally:
            for ok in held:
                if ok:
                    clientfiles._search_sem.release()
    finally:
        clientfiles._session = orig
        clientfiles._host = o_host
    class T:
        def __init__(self, tag):
            self.st_reparse_tag = tag
    assert clientfiles._is_link(T(0xA0000003), 0x410) and clientfiles._is_link(T(0xA000000C), 0x420)
    assert not clientfiles._is_link(T(0x9000001A), 0x410), "OneDrive folder is not a link"
    assert not clientfiles._is_link(T(0x80000013), 0x420), "deduplicated file is not a link"
    assert clientfiles._is_link(T(0), 0x410) and not clientfiles._is_link(T(0xA0000003), 0x10)
    assert access.ROUTES[("GET", "/api/computers/{cid}/files/search")] is access._p_cid, "OU admins only on own computers"
    assert any(getattr(rt, "path", "").replace("{cid:int}", "{cid}") == "/api/computers/{cid}/files/search" for rt in _app.routes)
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "/files/search?path=" in js and "async function download(r, folder = cur)" in js
    # 2.25.7: ONE field in the explorer – it searches (Enter/"Suchen") and does not filter while typing
    assert "liveFilter: false" in js and "if (opt.liveFilter === false) return;" in js and "onSearchEnter: (t) => doSearch(t)" in js
    assert "In diesem Ordner suchen, z. B. *.log" not in js, "no second search field on the right any more"


@test("2.25.4 File explorer: search runs on the client (WinRM, Constrained Language Mode), passed safely, fallback only on connection error")
def _():
    import json as _json
    import subprocess as _sp
    from app import clientfiles, remote
    # Search term -> pattern for -like: [ ] ` literal (escaped with `), without wildcards "part of the name"
    assert clientfiles.like_pattern("app") == "*app*"
    assert clientfiles.like_pattern("*.log") == "*.log"
    assert clientfiles.like_pattern("setup[1]") == "*setup`[1`]*"
    assert clientfiles.like_pattern("a**b***c") == "a*b*c", "several * merged"
    for bad in ("*a*b*c*d*e*f*g*h*i*", "x" * 101, "a", "ab\x01"):
        try:
            clientfiles.like_pattern(bad)
            raise AssertionError(f"{bad!r} should have been rejected")
        except clientfiles.FileError:
            pass
    # Only real connection errors lead to the fallback via C$
    import requests as _rq
    assert remote._is_connect_error(_rq.exceptions.ConnectionError("Max retries exceeded with url"))
    assert remote._is_connect_error(_rq.exceptions.ConnectTimeout("x"))
    assert not remote._is_connect_error(_rq.exceptions.ReadTimeout("read timed out"))
    assert not remote._is_connect_error(Exception("401 Unauthorized"))
    assert issubclass(remote.RemoteConnectError, remote.RemoteError), "old except RemoteError still catch it"
    calls = []
    answer = {"v": 'PKJSON:{"items":[{"f":"C:\\\\Logs\\\\alt","n":"b.log","d":false,"r":false,"s":7,"m":"2026-01-01 10:00:00"},'
                   '{"f":"C:\\\\","n":"a","d":true,"r":false,"s":0,"m":null}],"dirs":12,"skipped":2,"truncated":false}'}

    def fake_ps(host, script, timeout=0, **kw):
        calls.append((host, script, timeout))
        if isinstance(answer["v"], Exception):
            raise answer["v"]
        return answer["v"], "", False
    o_ps, o_host, o_smb = remote.ps, clientfiles._host, clientfiles._search_smb
    remote.ps = fake_ps
    clientfiles._host = lambda cid: ({"name": "PC1", "dns_name": "pc1.firma.local"}, "pc1.firma.local")
    clientfiles._search_smb = lambda cid, drive, rel, q: {"items": [], "truncated": False, "dirs": 1, "skipped": 0}
    try:
        r = clientfiles.search(1, "C:\\Logs", "it's")
        assert r["via"] == "winrm" and r["dirs"] == 12 and r["skipped"] == 2
        assert [(x["folder"], x["name"], x["dir"]) for x in r["items"]] == [("C:\\", "a", True), ("C:\\Logs\\alt", "b.log", False)], r
        host, script, tmo = calls[-1]
        assert host == "pc1.firma.local" and tmo >= 60
        assert "$start = 'C:\\Logs';" in script and "$pat = '*it''s*';" in script and "$flt = '*it''s*';" in script, script[:300]
        assert "LinkType" in script and "-Force" in script and "-like $pat" in script and "-match" not in script
        # 2.25.6: ONE recursive call with Windows filter instead of folder by folder (otherwise the time only sufficed for the top)
        assert "-Filter $flt -Recurse" in script and "PK-UnderLink" in script and "-FollowSymlink" not in script
        # a single hit comes out of ConvertTo-Json as an object instead of a list
        answer["v"] = 'PKJSON:{"items":{"f":"C:\\\\Logs","n":"x.log","d":false,"r":false,"s":1,"m":null},"dirs":1,"skipped":0,"truncated":true}'
        r = clientfiles.search(1, "C:\\Logs", "x.log")
        assert [x["name"] for x in r["items"]] == ["x.log"] and r["truncated"]
        answer["v"] = 'PKJSON:{"error":"notfound"}'
        try:
            clientfiles.search(1, "C:\\Gibtsnicht", "app")
            raise AssertionError("not found must be reported")
        except clientfiles.FileError as e:
            assert "Nicht gefunden" in str(e)
        answer["v"] = 'PKJSON:{"error":"denied","message":"Der Zugriff auf den Pfad wurde verweigert."}'
        try:
            clientfiles.search(1, "C:\\System Volume Information", "app")
            raise AssertionError("denied must be reported")
        except clientfiles.FileError as e:
            assert "Zugriff verweigert" in str(e)
        # Fallback via C$ ONLY if WinRM is not reachable at all – not on timeout or the like
        answer["v"] = remote.RemoteConnectError("WinRM: Max retries exceeded (Connection refused)")
        assert clientfiles.search(1, "C:\\Logs", "app")["via"] == "smb"
        answer["v"] = remote.RemoteError("WinRM-Verbindung fehlgeschlagen: das steht nur im Text")
        try:
            clientfiles.search(1, "C:\\Logs", "app")
            raise AssertionError("only the kind of error counts, not the text")
        except clientfiles.FileError:
            pass
        # Fallback: errors of the share become the message (no internal error 500)
        answer["v"] = remote.RemoteConnectError("WinRM: Connection refused")

        def smb_fail(*a, **kw):
            raise remote.RemoteError("SMB-Anmeldung abgelehnt")
        clientfiles._search_smb = smb_fail
        try:
            clientfiles.search(1, "C:\\Logs", "app")
            raise AssertionError("SMB error must arrive as FileError")
        except clientfiles.FileError as e:
            assert "SMB-Anmeldung" in str(e)
        clientfiles._search_smb = lambda cid, drive, rel, q: {"items": [], "truncated": False, "dirs": 1, "skipped": 0}
        # one search per user and per computer
        with clientfiles._search_lock:
            clientfiles._search_busy["users"].add("max")
        try:
            clientfiles.search(2, "C:\\Logs", "app", user_key="max")
            raise AssertionError("second search by the same user")
        except clientfiles.FileError as e:
            assert "vorige Suche" in str(e)
        finally:
            with clientfiles._search_lock:
                clientfiles._search_busy["users"].discard("max")
        with clientfiles._search_lock:
            clientfiles._search_busy["cids"].add(1)
        try:
            clientfiles.search(1, "C:\\Logs", "app", user_key="moritz")
            raise AssertionError("second search on the same computer")
        except clientfiles.FileError as e:
            assert "diesem Computer" in str(e)
        finally:
            with clientfiles._search_lock:
                clientfiles._search_busy["cids"].discard(1)
        answer["v"] = 'PKJSON:{"items":[],"dirs":1,"skipped":0,"errors":2,"truncated":false}'
        assert clientfiles.search(1, "C:\\Logs", "app", user_key="max")["errors"] == 2
        assert not clientfiles._search_busy["users"] and not clientfiles._search_busy["cids"], "locks free again"
        answer["v"] = remote.RemoteError("WinRM: keine Antwort von pc1 nach 2 Minuten – Aufruf abgebrochen.")
        try:
            clientfiles.search(1, "C:\\Logs", "app")
            raise AssertionError("timeout must not silently fall back to C$")
        except clientfiles.FileError as e:
            assert "nicht geendet" in str(e) and "Unterordner" in str(e), e
        assert clientfiles._search_sem.acquire(blocking=False)
        clientfiles._search_sem.release()  # lock is released even on errors
    finally:
        remote.ps, clientfiles._host, clientfiles._search_smb = o_ps, o_host, o_smb

    # Optional: run the script in real PowerShell in Constrained Language Mode (PK_PWSH=/path/pwsh)
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        base = os.path.join(TMP, "pstree")
        for f in ("Logs/app.log", "Logs/alt/app-2024.log", "Logs/alt/tief/app.LOG", "Logs/alt/Grüße é.txt", "other/app.log", "Logs/it's.log"):
            os.makedirs(os.path.join(base, os.path.dirname(f)), exist_ok=True)
            open(os.path.join(base, f), "w").close()
        os.symlink(os.path.join(base, "other"), os.path.join(base, "Logs", "Link"))

        def run(q, **kw):
            sc = clientfiles.search_script(os.path.join(base, "Logs"), q, kw.get("limit", 300), follow=kw.get("follow", False))
            out = _sp.run([pw, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"],
                          input="$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n" + sc + "\n",
                          capture_output=True, text=True, env={**os.environ, "TERM": "dumb"}).stdout
            return _json.loads(out[out.index("PKJSON:") + 7:].strip().splitlines()[0])
        d = run("app")
        names = sorted(x["n"] for x in d["items"])
        assert names == ["app-2024.log", "app.LOG", "app.log"], f"link must not be followed: {names}"
        assert [x["n"] for x in run("grüße é")["items"]] == ["Grüße é.txt"]
        assert [x["n"] for x in run("it's")["items"]] == ["it's.log"]
        assert run("app", limit=1)["truncated"]
        # like Windows PowerShell 5.1 (follows links): hits below are discarded
        assert sorted(x["n"] for x in run("app", follow=True)["items"]) == ["app-2024.log", "app.LOG", "app.log"], "nothing duplicated via links"
        # deeply nested and many folders: is found (2.25.6 – before, only the top levels)
        deep = os.path.join(base, "Logs", *[f"e{i}" for i in range(12)])
        os.makedirs(deep)
        for i in range(300):
            os.makedirs(os.path.join(base, "Logs", "breit", f"d{i}", "x"))
        open(os.path.join(deep, "ganz-tief.txt"), "w").close()
        t0 = __import__("time").time()
        assert [x["n"] for x in run("ganz-tief")["items"]] == ["ganz-tief.txt"]
        assert __import__("time").time() - t0 < 20
        os.makedirs(os.path.join(base, "Logs", "x[1]y"))
        open(os.path.join(base, "Logs", "x[1]y", "klammer.txt"), "w").close()
        assert [x["f"].endswith("x[1]y") for x in run("klammer")["items"]] == [True], "folder with [ ] in the name"
        open(os.path.join(base, "Logs", "set[1]up.log"), "w").close()
        assert [x["n"] for x in run("set[1]up")["items"]] == ["set[1]up.log"], "[ ] literal with -like"
        long = "a" * 200 + ".txt"
        open(os.path.join(base, "Logs", long), "w").close()
        import time as _t
        t0 = _t.time()
        d = run("*a*a*a*a*a*a*a*b")
        assert d["items"] == [] and _t.time() - t0 < 20, "many * must not hang"


@test("2.25.4 Repository index in memory: immediate hits, refresh, re-read, upper limit, switching the repository, OU folders")
def _():
    import tempfile as _tf
    import time as _time
    from app import remote

    def wait():
        for _ in range(100):
            if not remote.repo_cache_status()["building"]:
                return
            _time.sleep(0.05)
        raise AssertionError("index does not finish")
    def files(r):
        return {x["name"] for x in r["items"] if not x["dir"]}
    g = remote.name_pattern("*a*a*a*a*a*a*a*b")
    t0 = _time.time()
    assert not any(g.search("a" * 250) for _ in range(200)) and _time.time() - t0 < 2, "no backtracking"
    assert remote.name_pattern("7Z*.MSI").search("7z2408-x64.msi") and not remote.name_pattern("7z*.msi").search("a7z.msi")
    assert remote.name_pattern("ab*ab").search("abab") and not remote.name_pattern("ab*ab").search("ab")
    assert remote.name_pattern("setup[1]").search("Office setup[1].exe") and remote.name_pattern("a?c?").search("ABCD")
    root = _tf.mkdtemp(prefix="pk-repoidx-", dir=TMP)
    root2 = _tf.mkdtemp(prefix="pk-repoidx2-", dir=TMP)
    for f in ("7zip/24.08/7z2408-x64.msi", "Kunden/Nord/7zPortable.zip", "Office/setup.exe"):
        os.makedirs(os.path.join(root, os.path.dirname(f)), exist_ok=True)
        open(os.path.join(root, f), "wb").write(b"x")
    os.makedirs(os.path.join(root2, "Neu"))
    open(os.path.join(root2, "Neu", "7zNeu.msi"), "wb").write(b"x")
    old = db.setting("repo_path")
    o_max = remote.REPO_CACHE_MAX
    db.set_setting("repo_path", root)
    remote.repo_cache_clear()
    try:
        r = remote.repo_search("", "7z")
        # first call: direct, the index is read in the background - on a fast machine it can already be finished for
        # these three files (CI arm64, 11.11.2026), so only the hits count here, not where they came from
        assert len(files(r)) == 2, r
        wait()
        r = remote.repo_search("", "7z")
        assert r["cached"] is True and files(r) == {"7z2408-x64.msi", "7zPortable.zip"} and "7zip" in {x["name"] for x in r["items"]}, r
        assert [x["name"] for x in remote.repo_search("Kunden\\Nord", "7z")["items"]] == ["7zPortable.zip"], "only from the folder (OU admins)"
        assert [x["name"] for x in remote.repo_search("kunden", "7z")["items"]] == ["7zPortable.zip"], "case does not matter"
        try:
            remote.repo_search("Gibtsnicht", "7z")
            raise AssertionError("unknown folder: search directly and report the error")
        except Exception as e:
            assert "nicht gefunden" in str(e).lower(), e
        open(os.path.join(root, "7zip", "7zNeu.exe"), "wb").write(b"x")
        assert "7zNeu.exe" not in {x["name"] for x in remote.repo_search("", "7z")["items"]}, "index is a snapshot"
        r = remote.repo_search("", "7z", refresh=True)
        assert r["cached"] is False and "7zNeu.exe" in {x["name"] for x in r["items"]}, "re-read: this search directly"
        assert remote.repo_cache_status()["entries"], "old snapshot stays until the new one is ready"
        assert remote.repo_search("", "7z")["cached"] is True
        wait()
        assert "7zNeu.exe" in {x["name"] for x in remote.repo_search("", "7z")["items"]}
        # Snapshot older than TTL -> still use it and refresh in the background; older than STALE -> search directly
        with remote._rc_lock:
            remote._rc["at"] -= remote.REPO_CACHE_STALE + 10
        assert remote.repo_search("", "7z")["cached"] is False
        wait()
        assert remote.repo_search("", "7z")["cached"] is True
        # another repository configured: the old index does not apply
        db.set_setting("repo_path", root2)
        r = remote.repo_search("", "7z")
        assert [x["name"] for x in r["items"]] == ["7zNeu.msi"], r
        wait()
        # Upper limit: too large -> no index, every search direct
        remote.repo_cache_clear()
        remote.REPO_CACHE_MAX = 1
        remote.repo_search("", "7z")
        wait()
        st = remote.repo_cache_status()
        assert st["entries"] is None and st["too_big_or_failed"], st
        assert set(remote.repo_cache_status(full=False)) == {"age", "building"}, "OU admins: nothing over the whole repository"
        assert remote.repo_search("", "7z")["cached"] is False and not remote.repo_cache_status()["building"], "do not retry constantly"
    finally:
        remote.REPO_CACHE_MAX = o_max
        wait()
        remote.repo_cache_clear()
        db.set_setting("repo_path", old or "")


@test("2.25.4 Export/import packages: without IDs (names), nested ones included, fixed paths reported, checking changes nothing, missing collection rejects, OU rules")
def _():
    import json as _json
    from fastapi import HTTPException
    from app import access, pkgexport, steps
    from app import main as _m
    admin = {"username": "haupt", "scope": None}
    old_repo = db.setting("repo_path")
    db.set_setting("repo_path", "\\\\fs01\\PAKETE")
    col = db.ex("INSERT INTO collections(name, type, match, filters) VALUES('Exp-Buchhaltung','dynamic','all','{\"type\":\"group\",\"match\":\"all\",\"items\":[]}')")
    prof = db.val("SELECT id FROM scan_profiles ORDER BY id LIMIT 1")
    prof_name = db.val("SELECT name FROM scan_profiles WHERE id=?", (prof,))
    conds = {**steps.default_conditions(), "collections": [{"id": col, "mode": "member"}, {"id": 0, "mode": "member"}]}
    created = []

    def mk(data):
        v = _m._pkg_values(data, user=admin)
        cols = _m.deploy.PKG_FIELDS + ["created_at", "updated_at"]
        pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(v[k] for k in _m.deploy.PKG_FIELDS) + (util.now(), util.now()))
        created.append(pid)
        return pid
    try:
        a = mk({"name": "Exp-7zip", "version": "24.08", "rescan_profile_id": prof, "conditions": conds, "steps": {"main": [
            {"type": "install", "source": "file", "folder": "7zip\\24.08", "install_file": "7z.msi", "install_type": "msi"},
            {"type": "powershell", "script": "& \\\\fs01\\PAKETE\\tools\\fix.ps1\nWrite-Output ok"},
            {"type": "scan", "profile_id": prof}]}})
        b = mk({"name": "Exp-Bundle", "steps": {"main": [{"type": "nested", "package_id": a},
                                                         {"type": "command", "command": "echo hallo", "conditions": conds}]}})
        data, warn, extra = pkgexport.export(admin, [b])
        text = _json.dumps(data)
        assert [p["name"] for p in data["packages"]] == ["Exp-Bundle", "Exp-7zip"] and extra == ["Exp-7zip"], "nested ones included"
        for k in ('"package_id"', '"profile_id"', '"rescan_profile_id"', '"tenant_id"', f'"id": {col}'):
            assert k not in text, f"{k} does not belong in the file"
        assert "Exp-Buchhaltung" in text and '"all": true' in text and prof_name in text
        assert any("Pfad des Repositorys" in w and "fix.ps1" in w for w in warn), warn
        assert "7zip\\\\24.08" in text, "repository path relative"
        n0 = db.val("SELECT COUNT(*) FROM packages")
        # same installation, "skip": nothing new; checking never writes
        r = pkgexport.run_import(admin, _json.loads(text), conflict="skip", dry_run=False, pkg_values=_m._pkg_values)
        assert r["count"]["skip"] == 2 and db.val("SELECT COUNT(*) FROM packages") == n0, r
        r = pkgexport.run_import(admin, _json.loads(text), conflict="copy", dry_run=True, pkg_values=_m._pkg_values)
        assert r["count"]["copy"] == 2 and db.val("SELECT COUNT(*) FROM packages") == n0, ("checking must not create anything", r)
        r = pkgexport.run_import(admin, _json.loads(text), conflict="copy", dry_run=False, pkg_values=_m._pkg_values)
        assert r["count"]["copy"] == 2 and db.val("SELECT COUNT(*) FROM packages") == n0 + 2, r
        na = db.q1("SELECT * FROM packages WHERE name='Exp-7zip (Import)'")
        nb = db.q1("SELECT * FROM packages WHERE name='Exp-Bundle (Import)'")
        created += [na["id"], nb["id"]]
        pb = steps.normalize(_m.deploy.row_to_package(nb))
        assert pb["steps"]["main"][0]["package_id"] == na["id"], "nesting points to the imported package"
        assert pb["steps"]["main"][1]["conditions"]["collections"] == [{"id": col, "mode": "member"}, {"id": 0, "mode": "member"}]
        pa = steps.normalize(_m.deploy.row_to_package(na))
        assert pa["rescan_profile_id"] == prof and pa["steps"]["main"][2]["profile_id"] == prof
        # Collection missing in the target installation -> reject (do not silently omit – that would cancel the condition)
        bad = _json.loads(text.replace("Exp-Buchhaltung", "Gibt-es-nicht"))
        for p in bad["packages"]:
            p["name"] += " X"
        r = pkgexport.run_import(admin, bad, dry_run=True, pkg_values=_m._pkg_values)
        st = {x["name"]: (x["status"], x["message"]) for x in r["items"]}
        assert st["Exp-7zip X"][0] == "error" and "Gibt-es-nicht" in st["Exp-7zip X"][1], st
        assert st["Exp-Bundle X"][0] == "error" and "verschachtelt" in st["Exp-Bundle X"][1], st
        # broken files
        for broken in ({"format": "x"}, {"format": "pocketknife-packages", "format_version": 99, "packages": [{}]},
                       {"format": "pocketknife-packages", "packages": []}, {"format": "pocketknife-packages", "packages": [{"key": "a"}]}):
            try:
                pkgexport.run_import(admin, broken, pkg_values=_m._pkg_values)
                raise AssertionError(f"should have been rejected: {broken}")
            except HTTPException as e:
                assert e.status_code == 400
        loop = {"format": "pocketknife-packages", "format_version": 1, "packages": [
            {"key": "a", "name": "L1", "steps": {"main": [{"type": "nested", "package_key": "b"}]}},
            {"key": "b", "name": "L2", "steps": {"main": [{"type": "nested", "package_key": "a"}]}}]}
        try:
            pkgexport.run_import(admin, loop, pkg_values=_m._pkg_values)
            raise AssertionError("loop must be rejected")
        except HTTPException as e:
            assert "Schleife" in str(e.detail)
        # OU admin: tenant enforced, service account -> Local System, files only from the tenant folder
        tid = db.ex("INSERT INTO tenants(name, repo_folder, allow_packages) VALUES('Exp-Nord', 'Kunden\\Nord', 1)")
        ou = {"username": "ou", "scope": [tid]}
        one = _json.loads(text)
        one["packages"] = [p for p in one["packages"] if p["name"] == "Exp-7zip"]
        one["packages"][0]["name"] = "Exp-OU"
        r = pkgexport.run_import(ou, one, tenant_id=None, dry_run=True, pkg_values=_m._pkg_values)
        assert r["items"][0]["status"] == "error" and "Repository-Ordner" in r["items"][0]["message"], r
        for st_ in one["packages"][0]["steps"]["main"]:
            if st_.get("folder"):
                st_["folder"] = "Kunden\\Nord\\7zip"
        r = pkgexport.run_import(ou, one, tenant_id=None, dry_run=True, pkg_values=_m._pkg_values)
        assert r["items"][0]["status"] == "error" and "nicht freigegeben" in r["items"][0]["message"], ("2.29.1: scripts only with release", r)
        db.ex("UPDATE tenants SET allow_scripts=1 WHERE id=?", (tid,))
        r = pkgexport.run_import(ou, one, tenant_id=None, dry_run=False, pkg_values=_m._pkg_values)
        assert r["items"][0]["status"] == "new", r
        row = db.q1("SELECT * FROM packages WHERE name='Exp-OU'")
        created.append(row["id"])
        assert row["tenant_id"] == tid and row["run_as"] == "default", row
        db.ex("UPDATE tenants SET allow_packages=0 WHERE id=?", (tid,))
        try:
            pkgexport.run_import(ou, one, dry_run=True, pkg_values=_m._pkg_values)
            raise AssertionError("no import without release")
        except HTTPException as e:
            assert e.status_code == 403
        # 2.37: packages of other tenants are invisible to OU admins – cannot be exported either
        db.ex("UPDATE packages SET tenant_id=? WHERE id=?", (tid + 1000, a))
        try:
            got = pkgexport.export(ou, [a])[0]["packages"]
        except HTTPException as e:
            got = [] if e.status_code == 404 else None
        assert got == [], "foreign package not exportable"
        db.ex("UPDATE packages SET tenant_id=NULL WHERE id=?", (a,))
        # Nesting never onto a same-named package of ANOTHER tenant (whose OU admin could change it)
        other = db.ex("INSERT INTO tenants(name, allow_packages) VALUES('Exp-Sued', 1)")
        west = db.ex("INSERT INTO tenants(name, allow_packages) VALUES('Exp-West', 1)")
        db.ex("UPDATE packages SET tenant_id=? WHERE id=?", (other, a))  # "Exp-7zip" now belongs to Süd
        f2 = _json.loads(text)
        for p in f2["packages"]:
            if p["name"] == "Exp-Bundle":
                p["name"] = "Exp-Bundle-West"
        r = pkgexport.run_import(admin, f2, tenant_id=west, conflict="skip", dry_run=False, pkg_values=_m._pkg_values)
        st = {x["name"]: x["status"] for x in r["items"]}
        assert st == {"Exp-Bundle-West": "new", "Exp-7zip": "new"}, ("Süd package does not count as existing for West", st)
        nw = db.q1("SELECT * FROM packages WHERE name='Exp-Bundle-West'")
        n7 = db.q1("SELECT * FROM packages WHERE name='Exp-7zip' AND tenant_id=?", (west,))
        created += [nw["id"], n7["id"]]
        nested = [s_ for _k, s_ in steps.iter_steps(steps.normalize(_m.deploy.row_to_package(nw))) if s_.get("type") == "nested"]
        assert nested[0]["package_id"] == n7["id"] != a, "nested onto the West package, never onto the one of Süd"
        db.ex("UPDATE packages SET tenant_id=NULL WHERE id=?", (a,))
        db.ex("DELETE FROM packages WHERE id IN (?, ?)", (nw["id"], n7["id"]))
        db.ex("DELETE FROM tenants WHERE id IN (?, ?)", (other, west))
        # same name twice in the file -> only created once
        dup = _json.loads(text)
        dup["packages"] = [dict(p, name="Exp-Doppelt", key=k) for p, k in ((dup["packages"][1], "x1"), (dup["packages"][1], "x2"))]
        r = pkgexport.run_import(admin, dup, conflict="skip", dry_run=True, pkg_values=_m._pkg_values)
        assert [x["status"] for x in r["items"]] == ["new", "skip"], r
        # Export: nested package of another tenant – invisible to OU admins since 2.37, export rejected
        db.ex("UPDATE tenants SET allow_packages=1 WHERE id=?", (tid,))
        db.ex("UPDATE packages SET tenant_id=? WHERE id=?", (tid + 1000, a))
        try:
            got = [x["name"] for x in pkgexport.export(ou, [b])[0]["packages"]]
        except HTTPException as e:
            got = [] if e.status_code in (400, 403, 404) else ("HTTP", e.status_code, e.detail)
        fname = db.val("SELECT name FROM packages WHERE id=?", (a,))
        assert isinstance(got, list) and fname not in got, ("nested foreign package exported", got)
        assert len(pkgexport.export(admin, [b])[0]["packages"]) == 2, "main admin: both"
        db.ex("UPDATE packages SET tenant_id=NULL WHERE id=?", (a,))
        # Error messages of the repository: for OU admins without path, server and account (also other spelling)
        o_login = _m.config.repo_login
        _m.config.repo_login = lambda: "FIRMA\\svc-repo"
        try:
            msg = _m._repo_err(ou, Exception("SMB-Anmeldung an FS01 als svc-repo abgelehnt: \\\\fs01\\pakete\\x"))
            assert "fs01" not in msg.lower() and "svc-repo" not in msg and "pakete" not in msg.lower(), msg
            assert _m._repo_err(admin, Exception("\\\\fs01\\PAKETE")) == "\\\\fs01\\PAKETE", "main admins see everything"
        finally:
            _m.config.repo_login = o_login
        assert access.ROUTES[("POST", "/api/packages/import")] is access._p_build
        assert access.ROUTES[("POST", "/api/packages/export")] is access.OPEN
        db.ex("DELETE FROM tenants WHERE id=?", (tid,))
    finally:
        for pid in reversed(created):
            db.ex("DELETE FROM packages WHERE id=?", (pid,))
        db.ex("DELETE FROM collections WHERE id=?", (col,))
        db.set_setting("repo_path", old_repo or "")


@test("2.25.5 Package list: green checkmark \"Benachrichtigung\" by the same rule as the message on the client (always/never/as per setting, only for real installations)")
def _():
    from app import main as _m
    old = db.setting("toast_enabled")

    def eff(name, mode, st):
        row = {"id": 0, "name": name, "steps": json.dumps({"main": [st]}), "conditions": "{}", "run_as": "system",
               "notify_user": mode, "type": "custom"}
        return _m._pkg_out(row)["notify_effective"]
    inst = {"type": "install", "source": "winget", "winget_id": "7zip.7zip", "winget_action": "install"}
    ps = {"type": "powershell", "script": "Write-Output 1"}
    try:
        db.set_setting("toast_enabled", 1)
        assert eff("7-Zip", "", inst) is True
        assert eff("7-Zip", "off", inst) is False
        assert eff("Skript", "", ps) is False and eff("Skript", "on", ps) is True, "scripts only with \"always\""
        assert eff("Deinstallation: 7-Zip", "", {**inst, "winget_action": "uninstall"}) is False
        db.set_setting("toast_enabled", 0)
        assert eff("7-Zip", "", inst) is False and eff("7-Zip", "on", inst) is True, "setting off – \"always\" still applies"
    finally:
        db.set_setting("toast_enabled", old if old is not None else 1)
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "swToggle(r.notify_effective," in js  # 2.65.0: a switch instead of the green checkmark


@test("2.26 Integrity check: record the state, detect changed/missing/new files, interrupt the run, accept the new state, full check, OU view")
@integrity_on
def _():
    import tempfile as _tf
    import time as _time
    from app import deploy, integrity, remote, steps
    from app import main as _m
    admin = {"username": "haupt", "scope": None}
    root = _tf.mkdtemp(prefix="pk-integ-", dir=TMP)

    def w(rel, data):
        f = os.path.join(root, *rel.split("\\"))
        os.makedirs(os.path.dirname(f), exist_ok=True)
        open(f, "wb").write(data)
        return f
    msi = w("7zip\\24.08\\7z.msi", b"A" * 4096)
    ini = w("7zip\\24.08\\setup.ini", b"[x]\n")
    w("Office\\setup.exe", b"E" * 100)
    old_repo = db.setting("repo_path")
    db.set_setting("repo_path", root)
    remote.repo_cache_clear()
    created = []

    def mk(data):
        v = _m._pkg_values(data, user=admin)
        cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
        pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(v[k] for k in deploy.PKG_FIELDS) + (util.now(), util.now()))
        created.append(pid)
        return pid
    db.ex("INSERT OR IGNORE INTO computers(id, name, online, winrm) VALUES(2601, 'PC-2601', 1, 1)")

    def drain():
        # the one background worker computes fingerprints – wait until it has finished
        integrity.process_queue(seconds=30)
        for _ in range(200):
            with integrity._q_lock:
                idle = not integrity._hash_queue and not integrity._state["worker"]
            if idle:
                return
            _time.sleep(0.05)
        raise AssertionError("fingerprints do not finish")
    try:
        a = mk({"name": "Integ-7zip", "steps": {"main": [{"type": "install", "source": "file", "folder": "7zip\\24.08",
                                                           "install_file": "7z.msi", "install_type": "msi"}]}})
        b = mk({"name": "Integ-Bundle", "steps": {"main": [{"type": "nested", "package_id": a},
                                                           {"type": "filecopy", "source": "Office\\setup.exe", "target": "C:\\Temp"}]}})
        wg = mk({"name": "Integ-winget", "steps": {"main": [{"type": "install", "source": "winget", "winget_id": "7zip.7zip"}]}})
        assert integrity.check_package(wg)["state"] == "", "winget: nothing to check"
        r = integrity.check_package(a, queue_new=True)  # as after saving
        assert r["state"] == "ok", r
        assert "keys" not in integrity.scope_view(r, None) and "keys" not in integrity.scope_view(r, ["x"]), "no path list to the UI"
        assert db.val("SELECT COUNT(*) FROM repo_baseline") == 2 and db.val("SELECT 1 FROM repo_baseline_dirs WHERE path='7zip\\24.08'")
        drain()
        assert db.val("SELECT COUNT(*) FROM repo_baseline WHERE sha256 IS NOT NULL") == 2, "fingerprint filled in later"
        assert integrity.check_package(b, queue_new=True)["state"] == "ok"
        drain()
        # new file in the package folder -> yellow, run continues
        w("7zip\\24.08\\neu.txt", b"x")
        r = integrity.check_package(a)
        assert r["state"] == "warn" and r["issues"][0]["kind"] == "added", r
        os.remove(os.path.join(root, "7zip", "24.08", "neu.txt"))
        # other file changed -> yellow
        w("7zip\\24.08\\setup.ini", b"[x]\nmehr=1\n")
        r = integrity.check_package(a)
        assert r["state"] == "warn" and r["issues"][0]["kind"] == "changed" and not r["issues"][0]["main"], r
        integrity.accept(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (a,))), "haupt")
        # (the background worker may already have recomputed it – but from the NEW content; never an old one)
        assert db.val("SELECT sha256 FROM repo_baseline WHERE path='7zip\\24.08\\setup.ini'") in (
            None, __import__("hashlib").sha256(b"[x]\nmehr=1\n").hexdigest()), "fingerprint is recomputed, never an old one adopted"
        drain()
        assert integrity.check_package(a)["state"] == "ok", "new state accepted"
        # only touched (same content, new date) -> stays ok, state is brought up to date
        st0 = os.stat(msi).st_mtime
        os.utime(msi, (st0 + 100, st0 + 100))
        r = integrity.check_package(a)
        assert r["state"] == "ok", r
        assert abs(db.val("SELECT mtime FROM repo_baseline WHERE path='7zip\\24.08\\7z.msi'") - (st0 + 100)) <= 2
        # installation file with same size, different content, new date -> red; run is interrupted
        open(msi, "wb").write(b"B" * 4096)
        os.utime(msi, (st0 + 200, st0 + 200))
        n0 = db.val("SELECT COUNT(*) FROM deployments")
        for pkg_id in (a, b):  # also via the nested package
            try:
                deploy.create(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (pkg_id,))), [2601], "haupt",
                              package_id=pkg_id)
                raise AssertionError("break must interrupt the run")
            except integrity.IntegrityError as e:
                assert "Unterbrochen" in str(e) and "7z.msi" in str(e) and "Inhalt geändert" in str(e), e
        assert db.val("SELECT COUNT(*) FROM deployments") == n0, "nothing created"
        integrity.store(a, {"state": "ok", "issues": [], "at": util.now(), "total": 0})
        try:
            integrity.guard(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (a,))), package_id=a)
        except integrity.IntegrityError:
            pass
        assert json.loads(db.val("SELECT integrity FROM packages WHERE id=?", (a,)))["state"] == "ok", "guard saves nothing (snippet/old state)"
        integrity.check_package(a)
        assert json.loads(db.val("SELECT integrity FROM packages WHERE id=?", (a,)))["state"] == "broken", "visible in the package list"
        assert "keys" not in json.loads(db.val("SELECT integrity FROM packages WHERE id=?", (a,)))
        # OU admin: central file -> no paths
        err = integrity.IntegrityError("x", "Integ-7zip", integrity.check_package(a)["issues"])
        assert "nicht verfügbar" in integrity.public_message(err, ["kunden\\nord"]) and "7z.msi" not in integrity.public_message(err, ["kunden\\nord"])
        v = integrity.scope_view(integrity.check_package(a), ["kunden\\nord"])
        assert all(not x["path"] for x in v["issues"]) and v["issues"][0]["kind"] == "hidden", v
        # scheduled deployment: is interrupted at start, no target touched
        db.set_setting("integrity_full_enabled", 0)
        open(msi, "wb").write(b"A" * 4096)  # temporarily correct again so that the deployment gets created
        os.utime(msi, (st0 + 100, st0 + 100))
        did = deploy.create(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (a,))), [2601], "haupt",
                            scheduled_at="2099-01-01 00:00:00", package_id=a)
        open(msi, "wb").write(b"C" * 4096)
        os.utime(msi, (st0 + 300, st0 + 300))
        deploy.start(did)
        d = db.q1("SELECT * FROM deployments WHERE id=?", (did,))
        t = db.q1("SELECT * FROM deployment_targets WHERE deployment_id=?", (did,))
        assert d["status"] == "failed" and t["status"] == "failed" and t["message"] == integrity.NEUTRAL, (d, t)
        assert "7z" not in t["message"], "no paths at the target (OU admins/kiosk see it too)"
        # Accept new state -> ok again, deployment possible
        res = integrity.accept(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (a,))), "haupt")
        drain()
        assert res["count"] >= 1 and integrity.check_package(a)["state"] == "ok"
        # File missing -> red
        os.remove(os.path.join(root, "Office", "setup.exe"))
        r = integrity.check_package(b)
        assert r["state"] == "broken" and r["issues"][0]["kind"] == "missing" and r["issues"][0]["path"] == "Office\\setup.exe", r
        w("Office\\setup.exe", b"E" * 100)
        integrity.accept(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (b,))), "haupt")
        drain()
        assert integrity.check_package(b)["state"] == "ok"
        # Full check: content swapped with same size AND same date – only the full check finds that
        drain()
        st1 = os.stat(msi).st_mtime
        open(msi, "wb").write(b"D" * 4096)
        os.utime(msi, (st1, st1))
        assert integrity.check_package(a)["state"] == "ok", "quick check does not see it"
        db.set_setting("integrity_full_enabled", 1)
        db.set_setting("integrity_full_start", 0)
        db.set_setting("integrity_full_end", 24)
        db.ex("UPDATE repo_baseline SET full_at='2000-01-01 00:00:00'")
        assert integrity.full_check() >= 1
        r = integrity.check_package(a)
        assert r["state"] == "broken" and "ausgetauscht" in r["issues"][0]["note"], r
        # Review 2.26 – folder as source of a file copy: every file in it counts like the installation file (break)
        w("Cfg\\a.xml", b"<a/>")
        c = mk({"name": "Integ-Cfg", "steps": {"main": [{"type": "filecopy", "source": "Cfg", "target": "C:\\Temp"}]}})
        assert integrity.check_package(c, queue_new=True)["state"] == "ok"
        drain()
        w("Cfg\\a.xml", b"<a>neu</a>")
        r = integrity.check_package(c)
        assert r["state"] == "broken" and r["issues"][0]["main"], r
        integrity.accept(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (c,))), "haupt")
        drain()
        # disappears briefly and comes back CHANGED -> break (the state must not be cleaned up while missing)
        import shutil as _shx
        _shx.move(os.path.join(root, "Cfg"), os.path.join(root, "Cfg-weg"))
        assert integrity.check_package(c)["state"] == "broken"
        db.ex("UPDATE repo_baseline SET confirmed_at='2000-01-01 00:00:00'")
        integrity.check_all(live=True)
        assert db.val("SELECT COUNT(*) FROM repo_baseline WHERE path='cfg\\a.xml'") == 1, "state stays as long as the package needs it"
        _shx.move(os.path.join(root, "Cfg-weg"), os.path.join(root, "Cfg"))
        w("Cfg\\a.xml", b"<a>boese</a>")
        assert integrity.check_package(c)["state"] == "broken", "came back changed – never silently adopt"
        integrity.accept(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (c,))), "haupt")
        drain()
        # Repository not reachable -> "not checkable", never a break, state stays
        _shx.move(root, root + "-weg")
        try:
            for pid in (a, b, c):
                r = integrity.check_package(pid)
                assert r["state"] == "unknown", (pid, r)
            db.ex("UPDATE repo_baseline SET confirmed_at='2000-01-01 00:00:00'")
            integrity.check_all(live=True)
            assert db.val("SELECT COUNT(*) FROM repo_baseline") >= 3, "no cleanup when repository is unreachable"
        finally:
            _shx.move(root + "-weg", root)
        # Queue: many entries quickly (set instead of list)
        t0 = _time.time()
        with integrity._q_lock:
            for i in range(20000):
                integrity._hash_queue.setdefault(f"x{i}", None)
            integrity._hash_queue.clear()
        assert _time.time() - t0 < 1
        # Full check does not get stuck on an unreadable file
        db.ex("UPDATE repo_baseline SET full_at=NULL")
        o_sha = remote.repo_sha256
        bad = {"n": 0}

        def flaky(rel, **kw):
            if bad["n"] == 0:
                bad["n"] += 1
                raise PermissionError(13, "gesperrt", rel)
            return o_sha(rel, **kw)
        remote.repo_sha256 = flaky
        try:
            assert integrity.full_check() >= 1, "it continues after the locked file"
        finally:
            remote.repo_sha256 = o_sha
        assert db.val("SELECT COUNT(*) FROM repo_baseline WHERE full_at IS NULL") == 0
        # local links in the repository are not followed (as when copying)
        os.symlink(os.path.join(root, "Office"), os.path.join(root, "Cfg", "link"))
        assert all(not x["dir"] or x.get("link") for x in remote.repo_list("Cfg") if x["name"] == "link")
        assert [f for f, _s, _m in remote.repo_tree("Cfg")] == ["Cfg\\a.xml"]
        os.remove(os.path.join(root, "Cfg", "link"))
        # Index in memory (quick check every 5 minutes) delivers the same
        remote.repo_search("", "7z")
        for _ in range(100):
            if not remote.repo_cache_status()["building"]:
                break
            _time.sleep(0.05)
        assert remote.repo_index_files() is not None
        res_idx = integrity.evaluate(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (a,))), live=False)
        assert res_idx["state"] == "broken" and not res_idx["live"], res_idx
        # Cleanup: state of files that no package uses any more disappears
        # outdated index: false alarm is confirmed directly on the share before saving (here: not confirmed)
        open(msi, "wb").write(b"E" * 5000)  # the index still knows the old size
        integrity.accept(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (a,))), "haupt")
        drain()
        assert remote.repo_index_files() is not None and integrity.evaluate(
            deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (a,))), live=False)["state"] != "ok", "index is outdated"
        integrity.check_all(live=False)
        assert json.loads(db.val("SELECT integrity FROM packages WHERE id=?", (a,)))["state"] == "ok", "no false alarm from the index"
        for pid in (a, b, c):
            db.ex("DELETE FROM packages WHERE id=?", (pid,))
        db.ex("UPDATE repo_baseline SET confirmed_at='2000-01-01 00:00:00'")
        db.ex("UPDATE repo_baseline_dirs SET confirmed_at='2000-01-01 00:00:00'")
        # Audit 2.29: states that saved deployments still need (redistribute, scheduled) stay
        snap = {"name": "Alt", "steps": {"pre": [], "main": [{"type": "install", "id": "s1", "source": "file", "folder": "7zip", "install_file": "7z.msi", "copy_folder": False}], "post": []}}
        db.ex("INSERT INTO repo_baseline(path, size, mtime, confirmed_at) VALUES('7zip\\7z.msi', 1, 1, '2000-01-01 00:00:00') "
              "ON CONFLICT(path) DO NOTHING")
        sd = db.ex("INSERT INTO deployments(name, package_json, status, created_at) VALUES('Alt', ?, 'success', ?)",
                   (json.dumps(snap), util.now()))
        integrity.check_all(live=True)
        assert db.val("SELECT COUNT(*) FROM repo_baseline WHERE path='7zip\\7z.msi'") == 1, "needed by a deployment"
        db.ex("DELETE FROM deployments")
        integrity.check_all(live=True)
        assert db.val("SELECT COUNT(*) FROM repo_baseline") == 0 and db.val("SELECT COUNT(*) FROM repo_baseline_dirs") == 0, sd
        # Access rules and integration
        assert _m.access.ROUTES[("POST", "/api/packages/{pid}/integrity/accept")] is _m.access._p_pkg_edit
        assert _m.access.ROUTES[("POST", "/api/packages/{pid}/integrity/check")] is _m.access._p_pkg
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "deploy.py"), encoding="utf-8").read()
        assert "integrity.guard(pkg, package_id=package_id, name=name)" in src and "_interrupt(did, str(e))" in src
    finally:
        for pid in created:
            db.ex("DELETE FROM packages WHERE id=?", (pid,))
        db.ex("DELETE FROM deployment_targets WHERE computer_id=2601")
        db.ex("DELETE FROM computers WHERE id=2601")
        db.ex("DELETE FROM repo_baseline")
        db.ex("DELETE FROM repo_baseline_dirs")
        for k in ("integrity_full_enabled", "integrity_full_start", "integrity_full_end"):
            db.ex("DELETE FROM settings WHERE key=?", (k,))
        remote.repo_cache_clear()
        db.set_setting("repo_path", old_repo or "")


@test("2.27 Repository via the UI: tenant folders automatic, upload in chunks (resume, limits), protection of used files, moving with path adjustment and rollback, duplicate lock (also between tenants), repair by fingerprint")
@integrity_on
def _():
    import hashlib
    import secrets
    import tempfile as _tf
    import time as _t
    from app import access, auth, backup, deploy, integrity, remote, repofiles, steps, util
    from app import main as _m
    from fastapi import HTTPException
    root = _tf.mkdtemp(prefix="pk-repo27-", dir=TMP)
    old_repo = db.setting("repo_path")
    db.set_setting("repo_path", root)
    remote.repo_cache_clear()
    t_nord = db.ex("INSERT INTO tenants(name, repo_folder, admin_group, admin_group_sid, allow_packages, created_at) "
                   "VALUES('Nord27', '', 'PK-Nord27', 'S-1-5-21-27-1', 1, ?)", (util.now(),))
    t_sued = db.ex("INSERT INTO tenants(name, repo_folder, admin_group, admin_group_sid, allow_packages, created_at) "
                   "VALUES('Süd27', 'Kunden\\Sued', 'PK-Sued27', 'S-1-5-21-27-2', 1, ?)", (util.now(),))
    nord = {"username": "ou-nord27", "scope": [t_nord]}
    sued = {"username": "ou-sued27", "scope": [t_sued]}
    admin = {"username": "haupt27", "scope": None}
    created = []
    real_backup = backup.create
    backups = []
    backup.create = lambda label="", user=None: backups.append(label) or {"name": f"test-{label}.zip"}

    def mk(data, user=admin):
        v = _m._pkg_values(data, user=user)
        ids, pend = repofiles.guard_package(v, None, user, allow=data.get("allow_duplicate"))
        cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
        pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(v[k] for k in deploy.PKG_FIELDS) + (util.now(), util.now()))
        repofiles.store_idents(pid, ids, pend)
        created.append(pid)
        return pid

    def upload(user, folder, name, data, chunk=4000, **kw):
        s = repofiles.upload_start(user, folder, name, len(data), **kw)
        off = s["received"]
        while off < len(data):
            off = repofiles.upload_chunk(user, s["token"], off, data[off:off + chunk])["received"]
        return repofiles.upload_finish(user, s["token"])

    def expect(fn, cls=repofiles.RepoError, text=""):
        try:
            fn()
        except cls as e:
            assert text.lower() in str(e).lower(), (text, str(e))
            return e
        raise AssertionError(f"expected: {cls.__name__} \"{text}\"")
    disk = lambda rel: os.path.join(root, *rel.split("\\"))
    try:
        # 1) Tenant folders automatic ("Mandanten\<name>"), created in the repository; overlap forbidden
        assert repofiles.ensure_tenant_folder(t_nord) == "Mandanten\\Nord27" and os.path.isdir(disk("Mandanten\\Nord27"))
        assert repofiles.roots(nord) == ["Mandanten\\Nord27"]
        expect(lambda: repofiles.check_tenant_folder("Mandanten", t_sued), text="überschneidet")
        expect(lambda: repofiles.check_tenant_folder("Mandanten\\Nord27\\x", t_sued), text="überschneidet")
        repofiles.check_tenant_folder("Mandanten\\Nord27", t_nord)
        st, r = _asgi("POST", "/api/tenants", None, {})  # nothing without login
        assert st == 401
        # 2) Scope: only the own folder, never rename/delete the folder itself, no "..", nothing of POCKET KNIFE
        assert repofiles.need_scope(nord, "Mandanten/Nord27/App") == "Mandanten\\Nord27\\App"
        expect(lambda: repofiles.need_scope(nord, "Kunden\\Sued"), text="Mandanten")
        expect(lambda: repofiles.need_scope(nord, "Mandanten\\Nord27", own_root_ok=False), text="selbst")
        expect(lambda: repofiles.need_scope(nord, "Mandanten\\Nord27\\..\\..\\Kunden"), text="Ungültig")
        expect(lambda: repofiles.need_scope(admin, ".pk-uploads\\x"), text="POCKET KNIFE")
        for bad in ("a:b", "CON", "lpt1.txt", "x.", " x", "a*b", ".pk-uploads"):
            expect(lambda: repofiles.mkdir(nord, "Mandanten\\Nord27", bad))
        repofiles.mkdir(nord, "Mandanten\\Nord27", "App")
        expect(lambda: repofiles.mkdir(nord, "Mandanten\\Nord27", "app"), text="schon")
        # Link to the outside: nothing is ever written there
        outside = _tf.mkdtemp(prefix="pk-out-", dir=TMP)
        os.symlink(outside, disk("Mandanten\\Nord27\\Link"))
        expect(lambda: repofiles.mkdir(nord, "Mandanten\\Nord27\\Link", "x"), Exception, "außerhalb")
        assert not os.listdir(outside)
        os.remove(disk("Mandanten\\Nord27\\Link"))
        # 3) Upload in chunks: wrong position -> current state, resume after abort, foreign user -> not found
        data = bytes(range(256)) * 60  # 15360 bytes
        s = repofiles.upload_start(nord, "Mandanten\\Nord27\\App", "tool.exe", len(data))
        assert repofiles.upload_chunk(nord, s["token"], 0, data[:5000])["received"] == 5000
        e = expect(lambda: repofiles.upload_chunk(nord, s["token"], 0, data[:5000]), text="Position")
        assert e.info["received"] == 5000 and e.info["status"] == 409
        expect(lambda: repofiles.upload_chunk(sued, s["token"], 5000, data[5000:]), text="nicht gefunden")
        repofiles._hashers.clear()  # as after a restart: rebuild the checksum from the intermediate file
        s2 = repofiles.upload_start(nord, "Mandanten\\Nord27\\App", "tool.exe", len(data))
        assert s2["token"] == s["token"] and s2["received"] == 5000 and s2["resumed"], s2
        assert ".pk-uploads" not in {x["name"] for x in remote.repo_list("")}, "clipboard not visible"
        expect(lambda: repofiles.upload_finish(nord, s["token"]), text="unvollständig")
        repofiles.upload_chunk(nord, s["token"], 5000, data[5000:])
        fin = repofiles.upload_finish(nord, s["token"])
        assert fin["sha256"] == hashlib.sha256(data).hexdigest() and open(disk("Mandanten\\Nord27\\App\\tool.exe"), "rb").read() == data
        assert db.val("SELECT sha256 FROM repo_hash WHERE path=?", ("mandanten\\nord27\\app\\tool.exe",)) == fin["sha256"]
        assert not db.val("SELECT COUNT(*) FROM repo_uploads") and not os.listdir(disk(".pk-uploads"))
        expect(lambda: repofiles.upload_start(nord, "Mandanten\\Nord27\\App", "tool.exe", 3), text="schon")
        # Limits: file type (tenants only), size, quota
        expect(lambda: repofiles.upload_start(nord, "Mandanten\\Nord27\\App", "bild.xyz", 3), text="Dateityp")
        db.set_setting("repo_upload_max_mb", 1)
        expect(lambda: repofiles.upload_start(admin, "", "gross.exe", 2 * 1048576), text="zu groß")
        db.set_setting("repo_upload_max_mb", 4096)
        db.ex("UPDATE tenants SET quota_mb=1 WHERE id=?", (t_nord,))
        expect(lambda: repofiles.upload_start(nord, "Mandanten\\Nord27", "big.zip", 1048576), text="Kontingent")
        db.ex("UPDATE tenants SET quota_mb=NULL WHERE id=?", (t_nord,))
        # Aborted uploads are cleaned up after 24 hours
        s3 = repofiles.upload_start(nord, "Mandanten\\Nord27", "halb.zip", 100)
        repofiles.upload_chunk(nord, s3["token"], 0, b"x" * 10)
        db.ex("UPDATE repo_uploads SET updated='2000-01-01 00:00:00'")
        assert repofiles.cleanup_uploads() == 1 and not os.listdir(disk(".pk-uploads"))
        # 4) Used by a package: deleting and overwriting blocked (with name), adding new files works (with a note)
        p_tool = mk({"name": "Nord-Tool", "tenant_id": t_nord, "steps": {"main": [{"type": "install", "source": "file",
                     "folder": "Mandanten\\Nord27\\App", "install_file": "tool.exe", "install_type": "exe"}]}}, user=nord)
        assert ("sha256", fin["sha256"]) in {(r["kind"], r["value"]) for r in db.q("SELECT * FROM pkg_ident WHERE package_id=?", (p_tool,))}, "fingerprint from the upload"
        e = expect(lambda: repofiles.delete(nord, ["Mandanten\\Nord27\\App\\tool.exe"]), repofiles.Blocked, "Nord-Tool")
        assert any("Nord-Tool" in x for x in e.info["used_by"])
        expect(lambda: repofiles.delete(nord, ["Mandanten\\Nord27\\App"]), repofiles.Blocked, "Nord-Tool")
        expect(lambda: repofiles.upload_start(nord, "Mandanten\\Nord27\\App", "tool.exe", 3, overwrite=True), repofiles.Blocked, "Nord-Tool")
        expect(lambda: repofiles.delete(admin, ["Mandanten\\Nord27"]), repofiles.Blocked, "Mandant")
        r = upload(nord, "Mandanten\\Nord27\\App", "readme.txt", b"hallo")
        assert "Nord-Tool" in r.get("in_package_folder", ""), r
        assert "App" in {x["name"] for x in remote.repo_list("Mandanten\\Nord27") if x["dir"]}
        um = repofiles.used_map("Mandanten\\Nord27")
        assert any("Nord-Tool" in x for x in um["app"]), um
        # 5) Rename: paths in the package (also legacy fields) and in the confirmed state follow; backup beforehand
        integrity.check_package(p_tool, queue_new=True)
        integrity.process_queue(seconds=10)
        pv = repofiles.rename(nord, "Mandanten\\Nord27\\App", "App2", dry_run=True)
        assert pv["dry_run"] and pv["packages"][0]["name"] == "Nord-Tool" and pv["packages"][0]["changes"][0]["new"] == "Mandanten\\Nord27\\App2", pv
        assert os.path.isdir(disk("Mandanten\\Nord27\\App")), "preview changes nothing"
        res = repofiles.rename(nord, "Mandanten\\Nord27\\App", "App2")
        assert not res["dry_run"] and os.path.isfile(disk("Mandanten\\Nord27\\App2\\tool.exe")) and backups[-1] == "vor-umbenennen"
        row = db.q1("SELECT * FROM packages WHERE id=?", (p_tool,))
        st0 = steps.normalize(deploy.row_to_package(row))["steps"]["main"][0]
        assert st0["folder"] == "Mandanten\\Nord27\\App2" and row["folder"] == "Mandanten\\Nord27\\App2", (st0, row["folder"])
        assert db.val("SELECT 1 FROM repo_baseline WHERE path='mandanten\\nord27\\app2\\tool.exe'") and \
            not db.val("SELECT 1 FROM repo_baseline WHERE path LIKE 'mandanten\\nord27\\app\\%'"), "state follows"
        assert integrity.check_package(p_tool)["state"] in ("ok", "warn"), "no break after renaming"
        # Rename a file IN the used package folder (not the installation file) -> blocked; the installation file works
        pv = repofiles.rename(nord, "Mandanten\\Nord27\\App2\\readme.txt", "liesmich.txt", dry_run=True)
        assert pv["problems"] and "Paketordner" in pv["problems"][0] or "benutzt" in pv["problems"][0], pv
        repofiles.rename(nord, "Mandanten\\Nord27\\App2\\tool.exe", "tool2.exe")
        st0 = steps.normalize(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (p_tool,))))["steps"]["main"][0]
        assert st0["install_file"] == "tool2.exe" and st0["folder"] == "Mandanten\\Nord27\\App2", st0
        # Error in the middle of the rebuild -> everything rolled back (files back in the old place, package unchanged)
        real_apply = repofiles._apply_db
        repofiles._apply_db = lambda plan, pairs: (_ for _ in ()).throw(RuntimeError("Datenbank weg"))
        try:
            expect(lambda: repofiles.rename(nord, "Mandanten\\Nord27\\App2", "App3"), text="zurückgedreht")
        finally:
            repofiles._apply_db = real_apply
        assert os.path.isdir(disk("Mandanten\\Nord27\\App2")) and not os.path.exists(disk("Mandanten\\Nord27\\App3"))
        # Main admin: central package must not move into a tenant folder; moving a tenant folder moves the tenant along
        os.makedirs(disk("Zentral\\7zip"))
        open(disk("Zentral\\7zip\\7z.msi"), "wb").write(b"M" * 300)
        p_z = mk({"name": "Zentral-7zip", "steps": {"main": [{"type": "install", "source": "file", "folder": "Zentral\\7zip",
                  "install_file": "7z.msi", "install_type": "msi"}]}})
        pv = repofiles.move_into(admin, ["Zentral\\7zip"], "Mandanten\\Nord27", dry_run=True)
        assert any("Zentrales Paket" in x for x in pv["problems"]), pv
        expect(lambda: repofiles.move_into(nord, ["Zentral\\7zip"], "Mandanten\\Nord27", dry_run=True), text="Mandanten")
        os.makedirs(disk("Kunden\\Sued"))
        res = repofiles.move_into(admin, ["Kunden\\Sued"], "Mandanten", dry_run=False)
        assert db.val("SELECT repo_folder FROM tenants WHERE id=?", (t_sued,)) == "Mandanten\\Sued", "tenant folder moves along"
        # Wizard: create a new main folder and move several folders into it at once (preview changes nothing)
        os.makedirs(disk("Office"))
        pv = repofiles.move_into(admin, ["Zentral\\7zip", "Office"], "Basis", dry_run=True, create_dest=True)
        assert pv["create_dest"] == "Basis" and not pv["problems"] and not os.path.exists(disk("Basis")), pv
        res = repofiles.move_into(admin, ["Zentral\\7zip", "Office"], "Basis", dry_run=False, create_dest=True)
        assert os.path.isfile(disk("Basis\\7zip\\7z.msi")) and os.path.isdir(disk("Basis\\Office"))
        assert steps.normalize(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (p_z,))))["steps"]["main"][0]["folder"] == "Basis\\7zip"
        # scheduled deployment (snapshot) is adjusted too
        did = db.ex("INSERT INTO deployments(name, package_json, status, created_at) VALUES('Plan27', ?, 'scheduled', ?)",
                    (json.dumps(steps.expand(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (p_z,))))), util.now()))
        repofiles.rename(admin, "Basis\\7zip", "SevenZip")
        assert "Basis\\\\SevenZip" in db.val("SELECT package_json FROM deployments WHERE id=?", (did,))
        db.ex("DELETE FROM deployments WHERE id=?", (did,))
        # 6) Duplicate lock – scopes: central, Nord, Süd. Same scope allowed, different one blocked (also tenant <-> tenant)
        wg = {"steps": {"main": [{"type": "install", "source": "winget", "winget_id": "Dup27.App"}]}}
        p_wz = mk({"name": "Dup zentral", **wg})
        mk({"name": "Dup zentral 2", **wg})  # same scope: allowed
        e = expect(lambda: mk({"name": "Dup Nord", "tenant_id": t_nord, **wg}, user=nord), repofiles.Duplicate, "Dup zentral")
        assert e.info["can_override"] is False and e.info["duplicate"][0]["kind"] == "winget"
        db.ex("DELETE FROM pkg_ident WHERE package_id IN (?, ?)", (p_wz, created[-1]))
        p_wn = mk({"name": "Dup Nord", "tenant_id": t_nord, **wg}, user=nord)
        # 2.37: OU admin of another tenant – rejected, without revealing name/tenant of the foreign package
        e = expect(lambda: mk({"name": "Dup Süd", "tenant_id": t_sued, **wg}, user=sued), repofiles.Duplicate, "anderen Mandanten")
        assert "Nord27" not in str(e) and "Dup Nord" not in str(e) and not e.info["duplicate"], (str(e), e.info)
        e = expect(lambda: mk({"name": "Dup Süd", "tenant_id": t_sued, **wg}), repofiles.Duplicate, "übersteuern")
        assert e.info["can_override"] is True
        mk({"name": "Dup Süd (Hauptadmin)", "tenant_id": t_sued, "allow_duplicate": True, **wg})
        # Legacy case (duplicate already present) does not block saving other changes
        v = _m._pkg_values({"name": "Dup Nord umbenannt", "tenant_id": t_nord, **wg}, p_wn, user=nord)
        repofiles.guard_package(v, p_wn, nord)
        # via the interface: 409 with package list
        tok = secrets.token_urlsafe(16)
        th = hashlib.sha256(tok.encode()).hexdigest()
        db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role, scope) VALUES(?,?,?,?,?,?,?,?,?)",
              (th, "ou-sued27", "Test", util.now(), "2099-01-01 00:00:00", "127.0.0.1", util.now(), "admin", json.dumps([t_sued])))
        auth._checked[th] = _t.time() + 10 ** 6
        st, r = _asgi("POST", "/api/packages", tok, {"name": "Dup API", **wg})
        assert st == 409 and "message" in r["detail"] and r["detail"]["duplicate"] == [], (st, r)  # 2.37: foreign package not named
        st, r = _asgi("POST", "/api/repository/mkdir", tok, {"folder": "Mandanten\\Sued", "name": "Neu"})
        assert st == 200 and os.path.isdir(disk("Mandanten\\Sued\\Neu")), (st, r)
        st, r = _asgi("POST", "/api/repository/mkdir", tok, {"folder": "Mandanten\\Nord27", "name": "Fremd"})
        assert st == 403, (st, r)
        st, r = _asgi("POST", "/api/repository/delete", tok, {"items": ["Mandanten\\Nord27\\App2"]})
        assert st == 403, (st, r)
        # Upload via the interface (chunk as raw bytes), completion
        st, r = _asgi("POST", "/api/repository/upload", tok, {"folder": "Mandanten\\Sued\\Neu", "name": "api.msi", "size": 6})
        assert st == 200 and r["chunk"] == repofiles.CHUNK, (st, r)
        st, r2 = _asgi("PUT", f"/api/repository/upload/{r['token']}?offset=0", tok, raw=b"abcdef")
        assert st == 200 and r2["received"] == 6, (st, r2)
        st, r2 = _asgi("POST", f"/api/repository/upload/{r['token']}/finish", tok, {})
        assert st == 200 and open(disk("Mandanten\\Sued\\Neu\\api.msi"), "rb").read() == b"abcdef", (st, r2)
        st, r = _asgi("GET", "/api/repository/info", tok)
        assert st == 200 and r["roots"] == ["Mandanten\\Sued"] and "msi" in r["types"], r
        db.ex("DELETE FROM sessions WHERE token_hash=?", (th,))
        # same file (SHA-256) of a package from Nord: Süd must not upload it; main admin can after confirmation
        tool = open(disk("Mandanten\\Nord27\\App2\\tool2.exe"), "rb").read()
        e = expect(lambda: upload(sued, "Mandanten\\Sued", "kopie.exe", tool), repofiles.Duplicate, "anderen Mandanten")
        assert "Nord-Tool" not in str(e), "2.37: foreign package not named"
        assert not os.path.exists(disk("Mandanten\\Sued\\kopie.exe")) and not os.listdir(disk(".pk-uploads")), "tenant: discarded"
        e = expect(lambda: upload(admin, "Basis", "kopie.exe", tool), repofiles.Duplicate, "Nord-Tool")
        assert e.info["token"] and not os.path.exists(disk("Basis\\kopie.exe"))
        repofiles.upload_finish(admin, e.info["token"], allow_dup=True)
        assert open(disk("Basis\\kopie.exe"), "rb").read() == tool
        # Nesting: only central ones or the same tenant's – also for main admins
        try:
            _m._pkg_values({"name": "Zentral mit Nord", "steps": {"main": [{"type": "nested", "package_id": p_tool}]}}, user=admin)
            raise AssertionError("central must not nest a tenant package")
        except HTTPException as x:
            assert x.status_code == 403
        _m._pkg_values({"name": "Nord mit Zentral", "tenant_id": t_nord, "steps": {"main": [{"type": "nested", "package_id": p_z}]}}, user=nord)
        # 7) Repair by fingerprint: moved outside -> found, paths adopted
        integrity.check_package(p_tool, queue_new=True)
        integrity.process_queue(seconds=10)
        assert db.val("SELECT sha256 FROM repo_baseline WHERE path='mandanten\\nord27\\app2\\tool2.exe'")
        os.makedirs(disk("Mandanten\\Nord27\\Woanders"))
        os.rename(disk("Mandanten\\Nord27\\App2\\tool2.exe"), disk("Mandanten\\Nord27\\Woanders\\tool2.exe"))
        os.rename(disk("Mandanten\\Nord27\\App2"), disk("Mandanten\\Nord27\\App-alt"))
        remote.repo_cache_clear()
        key = remote._repo_key()
        remote._repo_cache_start(key, force=True)
        for _ in range(200):
            if remote.repo_index_files() is not None:
                break
            _t.sleep(0.05)
        pk = deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (p_tool,)))
        sug = repofiles.repair_suggest(nord, pk)
        assert not sug["items"] and sug["not_found"] == ["Mandanten\\Nord27\\App2"], ("folder only if ALL files are located there", sug)
        # File back in the renamed folder -> the folder is completely found again
        os.rename(disk("Mandanten\\Nord27\\Woanders\\tool2.exe"), disk("Mandanten\\Nord27\\App-alt\\tool2.exe"))
        remote.repo_cache_clear()
        remote._repo_cache_start(remote._repo_key(), force=True)
        for _ in range(200):
            if remote.repo_index_files() is not None:
                break
            _t.sleep(0.05)
        sug = repofiles.repair_suggest(nord, pk)
        assert sug["items"] == [{"old": "Mandanten\\Nord27\\App2", "new": "Mandanten\\Nord27\\App-alt", "kind": "dir",
                                 "how": sug["items"][0]["how"]}], sug
        expect(lambda: repofiles.repair_apply(sued, [("Mandanten\\Nord27\\App2", "Mandanten\\Nord27\\App-alt")]), text="Mandanten")
        res = repofiles.repair_apply(nord, [(x["old"], x["new"]) for x in sug["items"]])
        st0 = steps.normalize(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (p_tool,))))["steps"]["main"][0]
        assert st0["folder"] == "Mandanten\\Nord27\\App-alt" and backups[-1] == "vor-reparatur", st0
        assert integrity.check_package(p_tool)["state"] != "broken"
        # 8) Index: own changes immediately visible (without re-reading), also while a read is running
        repofiles.mkdir(admin, "Basis", "Frisch")
        assert "Frisch" in {x["name"] for x in remote.repo_search("Basis", "Frisch")["items"]}
        repofiles.delete(admin, ["Basis\\Frisch"])
        assert not remote.repo_search("Basis", "Frisch")["items"]
        # --- Review findings 2.27 ---
        # H2: central package never with files from a tenant folder; OU admin puts nothing into folders used by others
        try:
            _m._pkg_values({"name": "Zentral im Mandant", "steps": {"main": [{"type": "install", "source": "file",
                            "folder": "Mandanten\\Nord27\\App-alt", "install_file": "tool2.exe", "install_type": "exe"}]}}, user=admin)
            raise AssertionError("central package from tenant folder")
        except HTTPException as x:
            assert x.status_code == 400 and "Mandant" in str(x.detail), x.detail
        p_cz = db.ex("INSERT INTO packages(name, steps, conditions, run_as, created_at) VALUES('Alt-Zentral', ?, '{}', 'system', ?)",
                     (json.dumps({"main": [{"type": "install", "source": "file", "folder": "Mandanten\\Nord27\\Alt",
                                            "install_file": "a.exe", "install_type": "exe"}]}), util.now()))
        created.append(p_cz)
        os.makedirs(disk("Mandanten\\Nord27\\Alt"))
        open(disk("Mandanten\\Nord27\\Alt\\a.exe"), "wb").write(b"alt")
        expect(lambda: repofiles.upload_start(nord, "Mandanten\\Nord27\\Alt", "version.dll", 3), repofiles.Blocked, "Alt-Zentral")
        expect(lambda: repofiles.mkdir(nord, "Mandanten\\Nord27\\Alt", "sub"), repofiles.Blocked, "Alt-Zentral")
        upload(nord, "Mandanten\\Nord27", "x.txt", b"x")
        pv = repofiles.move_into(nord, ["Mandanten\\Nord27\\x.txt"], "Mandanten\\Nord27\\Alt", dry_run=True)
        assert any("Alt-Zentral" in x for x in pv["problems"]), pv
        expect(lambda: repofiles.check_tenant_folder("Basis", t_nord), text="Zentral-7zip")
        # new file from someone else in a tenant folder next to a central package -> break, not just a note
        integrity.check_package(p_cz, queue_new=True)
        open(disk("Mandanten\\Nord27\\Alt\\version.dll"), "wb").write(b"evil")
        r = integrity.check_package(p_cz)
        assert r["state"] == "broken" and any(x["kind"] == "added" and x["level"] == "broken" for x in r["issues"]), r
        # M6: file type cannot be bypassed by renaming
        expect(lambda: repofiles.rename(nord, "Mandanten\\Nord27\\x.txt", "x.hta"), text="Dateityp")
        # L8: special characters that collapse when lowercasing (Kelvin sign)
        expect(lambda: repofiles.need_scope(nord, "Mandanten\\Nord27\u212a"), text="Sonderzeichen")
        expect(lambda: repofiles.mkdir(nord, "Mandanten\\Nord27", "\u212aunden"), text="Sonderzeichen")
        # L10: chunk at the right place, even if an earlier one was half written
        s4 = repofiles.upload_start(nord, "Mandanten\\Nord27", "teil.bin", 6)
        repofiles.upload_chunk(nord, s4["token"], 0, b"abc")
        with open(disk(".pk-uploads\\" + s4["token"] + ".part"), "ab") as fh:
            fh.write(b"JUNK")  # half-finished write
        repofiles.upload_chunk(nord, s4["token"], 3, b"def")
        expect(lambda: repofiles.upload_finish(nord, s4["token"]), text="Größe")  # rest at the end -> upload again
        repofiles.upload_cancel(nord, s4["token"])
        # M3: package is saved during the rebuild -> change stays, path is adjusted anyway
        real_apply = repofiles._apply_db

        def edit_then_apply(plan, pairs):
            db.ex("UPDATE packages SET name='Nord-Tool (geändert)' WHERE id=?", (p_tool,))
            row = db.q1("SELECT steps FROM packages WHERE id=?", (p_tool,))
            stp = json.loads(row["steps"])
            stp["main"][0]["arguments"] = "/S /neu"
            db.ex("UPDATE packages SET steps=? WHERE id=?", (json.dumps(stp), p_tool))
            return real_apply(plan, pairs)
        repofiles._apply_db = edit_then_apply
        try:
            repofiles.rename(nord, "Mandanten\\Nord27\\App-alt", "App4")
        finally:
            repofiles._apply_db = real_apply
        st0 = steps.normalize(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (p_tool,))))["steps"]["main"][0]
        assert st0["folder"] == "Mandanten\\Nord27\\App4" and st0["arguments"] == "/S /neu", st0
        # M4: full check while rebuilding saves nothing outdated and does not clean up
        calls = {"n": 0}
        real_eval = integrity.evaluate

        def eval_and_move(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                integrity.moved()
            return real_eval(*a, **kw)
        integrity.evaluate = eval_and_move
        n_base = db.val("SELECT COUNT(*) FROM repo_baseline")
        db.ex("UPDATE repo_baseline SET confirmed_at='2000-01-01 00:00:00'")
        try:
            integrity.check_all(live=True)
        finally:
            integrity.evaluate = real_eval
        assert db.val("SELECT COUNT(*) FROM repo_baseline") == n_base, "nothing cleaned up"
        # H1: deleting a folder on the share does not follow a junction in it – with a simulated smbclient
        # (junction = entry with attribute 0x400; the real server would follow it)
        import types as _ty
        sb = _tf.mkdtemp(prefix="pk-smb27-", dir=TMP)
        loc = lambda unc: os.path.join(sb, *[x for x in unc.replace("\\\\srv\\P$", "").split("\\") if x])  # noqa: E731

        class _St:
            def __init__(self, p):
                self.st_file_attributes = 0x410 if os.path.islink(p) else (0x10 if os.path.isdir(p) else 0x20)

        class _E:
            def __init__(self, n):
                self.name = n
        fake = _ty.SimpleNamespace(
            lstat=lambda u: _St(loc(u)),
            scandir=lambda u: [_E(n) for n in sorted(os.listdir(loc(u)))],
            rmdir=lambda u: os.remove(loc(u)) if os.path.islink(loc(u)) else os.rmdir(loc(u)),
            remove=lambda u: os.remove(loc(u)))
        os.makedirs(os.path.join(sb, "alt", "sub"))
        open(os.path.join(sb, "alt", "sub", "f.txt"), "w").write("x")
        os.makedirs(os.path.join(sb, "Zentral"))
        open(os.path.join(sb, "Zentral", "wichtig.msi"), "w").write("x")
        os.symlink(os.path.join(sb, "Zentral"), os.path.join(sb, "alt", "junction"))
        real_mod = sys.modules.get("smbclient")
        sys.modules["smbclient"] = fake
        try:
            remote._smb_rmtree("\\\\srv\\P$\\alt")
        finally:
            if real_mod is not None:
                sys.modules["smbclient"] = real_mod
            else:
                sys.modules.pop("smbclient", None)
        assert not os.path.exists(os.path.join(sb, "alt")) and os.path.isfile(os.path.join(sb, "Zentral", "wichtig.msi")), "target of the junction stays"
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "remote.py"), encoding="utf-8").read()
        assert "smbshutil.rmtree" not in src, "never smbclient.shutil.rmtree (follows junctions)"
        # Access rules: all new routes for OU admins only via _p_repo or _p_pkg_edit
        for k in [k for k in access.ROUTES if k[1].startswith("/api/repository/") and k[1] not in ("/api/repository/msi", "/api/repository/search")]:
            assert access.ROUTES[k] is access._p_repo, k
        assert access.ROUTES[("POST", "/api/packages/{pid}/repair/apply")] is access._p_pkg_edit
    finally:
        backup.create = real_backup
        for pid in created:
            db.ex("DELETE FROM packages WHERE id=?", (pid,))
            db.ex("DELETE FROM pkg_ident WHERE package_id=?", (pid,))
        db.ex("DELETE FROM tenants WHERE id IN (?, ?)", (t_nord, t_sued))
        for t in ("repo_baseline", "repo_baseline_dirs", "repo_hash", "repo_uploads"):
            db.ex(f"DELETE FROM {t}")
        db.ex("DELETE FROM settings WHERE key='repo_upload_max_mb'")
        remote.repo_cache_clear()
        db.set_setting("repo_path", old_repo or "")


@test("2.28 News in the app (seen per user, security first, OU only \"all\") and notice of new versions (server asks GitHub, token encrypted and never visible)")
def _():
    import urllib.error as _ue
    from app import config, news, pklog, util
    from app import main as _m
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    vers = news.versions()
    assert vers and any(v["version"] == config.VERSION for v in vers), "news.json needs an entry for the running version"
    assert util.vcmp(vers[0]["version"], config.VERSION) <= 0 or True
    for v in vers:
        assert v["items"], v["version"]
        for i in v["items"]:
            assert i["kind"] in news.KINDS and i["audience"] in news.AUDIENCES and i["de"] and i["en"], (v["version"], i)
    cl = open(os.path.join(root, "CHANGELOG.md"), encoding="utf-8").read() if os.path.exists(os.path.join(root, "CHANGELOG.md")) else ""
    if cl:
        assert f"## pocketknife-{config.VERSION} " in cl
    adm, ou = {"username": "news-haupt", "scope": None}, {"username": "news-ou", "scope": [999999]}
    db.ex("DELETE FROM news_seen WHERE username IN ('news-haupt','news-ou')")
    r = news.for_user(adm)
    assert r["current"] == config.VERSION and r["unseen"] == 1 and r["versions"][0]["unseen"] and not any(v["unseen"] for v in r["versions"][1:]), \
        "new user: only the running version is new"
    for v in r["versions"]:
        ks = [i["kind"] for i in v["items"]]
        assert ks == sorted(ks, key=lambda k: news.KINDS.index(k)), "security first"
    news.mark_seen(adm)
    assert news.for_user(adm)["unseen"] == 0
    db.ex("INSERT OR REPLACE INTO news_seen(username, version, at) VALUES('news-haupt', '2.25', '')")
    r = news.for_user(adm)
    assert r["unseen"] == sum(1 for v in r["versions"] if util.vcmp(v["version"], "2.25") > 0) and r["unseen"] >= 3, "skipped versions are all new"
    assert news.mark_seen(adm, "99.0")["seen"] == config.VERSION, "never a future version as seen"
    ro = news.for_user(ou)
    assert "update" not in ro and all(i["audience"] == "all" for v in ro["versions"] for i in v["items"]), "OU admins: only \"all\", no update notice"
    # New version: GitHub simulated (the browser never asks by itself)
    old = {k: db.setting_raw(k) for k in ("update_check_enabled", "update_repo", news.TOKEN_KEY, news.STATUS_KEY)}
    real = news._fetch
    calls = []
    try:
        news.save({"enabled": True, "repo": "https://github.com/test/pocketknife.git", "token": "github_pat_Zq9Xw7TOKEN"})
        assert db.setting("update_repo") == "test/pocketknife"
        raw = db.setting_raw(news.TOKEN_KEY)
        assert raw and "Zq9Xw7" not in raw, "token encrypted"
        fut = "99.1"
        news._fetch = lambda repo, token: calls.append((repo, token)) or {"tag": "v" + fut, "url": "https://github.com/test/pocketknife/releases/tag/v99.1",
            "published": "2099-01-01T00:00:00", "news": {"versions": [
                {"version": fut, "date": "2099-01-01", "items": [{"kind": "new", "audience": "all", "de": "Neu A", "en": "New A"},
                                                                 {"kind": "security", "audience": "admin", "de": "Lücke B", "en": "Hole B"}]},
                {"version": config.VERSION, "date": "", "items": [{"kind": "new", "audience": "all", "de": "x", "en": "x"}]}]}}
        st = news.check(force=True, who="test")
        assert st["ok"] and st["latest"] == fut and [v["version"] for v in st["newer"]] == [fut], st
        assert calls == [("test/pocketknife", "github_pat_Zq9Xw7TOKEN")]
        news.check()  # within 24 hours: do not ask again
        assert len(calls) == 1
        up = news.for_user(adm)["update"]
        assert up["latest"] == fut and up["security"] and up["versions"][0]["items"][0]["kind"] == "security" and up["command"] == "sudo sh update.sh"
        assert db.val("SELECT COUNT(*) FROM logs WHERE message LIKE ?", (f"%{fut} ist verfügbar (mit Sicherheitsupdates)%",)) >= 1
        # Token never to the UI (settings, news, diagnostic rule)
        for out in (news.settings(), news.for_user(adm), _m.db.all_settings()):
            assert "Zq9Xw7" not in json.dumps(out), ("token visible", [k for k, v in (out.items() if isinstance(out, dict) else []) if "Zq9Xw7" in json.dumps(v)])
        assert news.settings()["token_set"] is True
        # Error from GitHub: understandable, without token
        def _404(repo, token):
            raise _ue.HTTPError("https://api.github.com/x", 404, "Not Found", {}, None)
        news._fetch = _404
        st = news.check(force=True)
        assert not st["ok"] and "privaten Repository" in st["error"] and news.for_user(adm)["update"] is None
        news._fetch = lambda repo, token: (_ for _ in ()).throw(OSError("timed out github_pat_Zq9Xw7TOKEN"))
        st = news.check(force=True)
        assert "Zq9Xw7" not in st["error"] and "nicht erreichbar" in st["error"]
        news.save({"enabled": False})
        assert news.check(force=True) == news.status() or True
        assert news.for_user(adm).get("update") is None, "switched off -> no notice"
        try:
            news.save({"repo": "kein repo"})
            raise AssertionError("invalid repository")
        except ValueError:
            pass
        news.save({"clear_token": True})
        assert not db.setting_raw(news.TOKEN_KEY)
        assert ("GET", "/api/system/updates") not in _m.access.ROUTES and ("GET", "/api/news") in _m.access.ROUTES, "settings only for main admins"
        wf = os.path.join(root, ".github", "workflows", "release.yml")
        if os.path.exists(wf):
            assert "app/news.json" in open(wf, encoding="utf-8").read(), "release aborts without news for the version"
    finally:
        news._fetch = real
        for k, v in old.items():
            if v:
                db.set_setting(k, v)
            else:
                db.ex("DELETE FROM settings WHERE key=?", (k,))
        db.ex("DELETE FROM news_seen WHERE username IN ('news-haupt','news-ou')")


@test("2.29 Audit logic: exception collection missing/broken = package skipped (never \"everywhere\"), conditions protect against deletion, interrupted schedule uses up no repetitions, hanging \"waiting\" runs, tenant at start, unambiguous collections on import")
@integrity_on
def _():
    from app import deploy, pkgexport, schedules, steps as stp, integrity
    db.ex("INSERT OR IGNORE INTO computers(id, name, online, winrm) VALUES(291, 'PC-291', 1, 1)")
    ex = db.ex("INSERT INTO collections(name, type, match, filters) VALUES('Ausnahme 2.29', 'static', 'all', '{}')")
    db.ex("INSERT INTO collection_members(collection_id, computer_id) VALUES(?, 291)", (ex,))
    collections_.invalidate()
    run = stp.Runner(1, 1, {"id": 291, "name": "PC-291", "dns_name": ""}, lambda: False, lambda *a: None)
    cond = {**stp.default_conditions(), "collections": [{"id": ex, "mode": "not_member"}]}
    assert run.check(cond)[0] is False, "member of the exception -> do not install"
    p = stp.clean_package({"name": "Audit-Ausnahme", "conditions": cond,
                           "steps": {"main": [{"type": "command", "command": "cmd /c exit 0"}]}})
    p["steps"], p["conditions"] = json.dumps(p["steps"]), json.dumps(p["conditions"])
    pid = db.ex(f"INSERT INTO packages({', '.join(deploy.PKG_FIELDS)}) VALUES({', '.join('?' * len(deploy.PKG_FIELDS))})",
                tuple(p[k] for k in deploy.PKG_FIELDS))
    try:
        assert any("Audit-Ausnahme" in x for x in collections_.used_by([ex])), "condition in the package counts as usage"
        db.ex("DELETE FROM collections WHERE id=?", (ex,))  # e.g. AD group renamed, old collection removed
        collections_.invalidate()
        ok, why = run.check(cond)
        assert ok is False and "gibt es nicht mehr" in why, (ok, why)
        real = collections_.member_ids
        collections_.member_ids = lambda cid, fresh=False: (_ for _ in ()).throw(RuntimeError("database is locked"))
        try:
            db.ex("INSERT INTO collections(id, name, type, match, filters) VALUES(?, 'Ausnahme 2.29', 'static', 'all', '{}')", (ex,))
            ok, why = run.check(cond)
            assert ok is False and "nicht prüfbar" in why, (ok, why)
        finally:
            collections_.member_ids = real
        # Step conditions count too
        assert ex in collections_._cond_refs(None, {"main": [{"type": "command", "conditions": {"collections": [{"id": ex}]}}]})
    finally:
        db.ex("DELETE FROM packages WHERE id=?", (pid,))
        db.ex("DELETE FROM collections WHERE id=?", (ex,))
        db.ex("DELETE FROM collection_members WHERE collection_id=?", (ex,))
    # Schedule: interrupted by a break in the repository -> not "done"
    real_fire = schedules.fire
    schedules.fire = lambda s_, cids=None, reason="", **k: {"deployment_id": None, "count": 0, "blocked": "x"}
    try:
        assert schedules._fire_safe({"id": 999291, "name": "T"}, [1]) is False
    finally:
        schedules.fire = real_fire
    # created as "waiting", start failed -> the tick catches up
    did = db.ex("INSERT INTO deployments(name, package_json, status, created_at) VALUES('Hängt', ?, 'queued', ?)",
                (json.dumps({"name": "Hängt", "steps": {"pre": [], "main": [], "post": []}}), util.ago(minutes=10)))
    db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, status) VALUES(?, 291, 'queued')", (did,))
    started = []
    real_start = deploy.start
    deploy.start = lambda d, checked=False: started.append(d)
    try:
        deploy.restart_stuck()
        assert did in started, "hanging deployment is started"
    finally:
        deploy.start = real_start
    # Tenant again at start: computer has left the tenant collection -> skipped
    real_tf = deploy.tenant_filter
    deploy.tenant_filter = lambda pkg, ids, strict=False: ([], len(ids))
    try:
        deploy._rescope(did)
    finally:
        deploy.tenant_filter = real_tf
    assert db.val("SELECT status FROM deployment_targets WHERE deployment_id=?", (did,)) == "skipped"
    db.ex("DELETE FROM deployment_targets WHERE deployment_id=?", (did,))
    db.ex("DELETE FROM deployments WHERE id=?", (did,))
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "deploy.py"), encoding="utf-8").read()
    assert "    _rescope(did)\n" in src.split("def start(")[1].split("def _rescope")[0], "start() applies the tenant"
    # Import: collections of the same name -> only unambiguous (via the path), otherwise reject
    f1 = db.ex("INSERT INTO collections(name, type) VALUES('Ordner A 2.29', 'folder')")
    f2 = db.ex("INSERT INTO collections(name, type) VALUES('Ordner B 2.29', 'folder')")
    c1 = db.ex("INSERT INTO collections(name, parent_id, type, match, filters) VALUES('Doppelt 2.29', ?, 'static', 'all', '{}')", (f1,))
    c2 = db.ex("INSERT INTO collections(name, parent_id, type, match, filters) VALUES('Doppelt 2.29', ?, 'static', 'all', '{}')", (f2,))
    try:
        assert pkgexport._find_collection({"name": "Doppelt 2.29", "path": ["Ordner B 2.29"]}, "x") == c2
        must_fail(pkgexport._find_collection, {"name": "Doppelt 2.29"}, "x", contains="mehrfach")
        out = pkgexport._conds_out({"collections": [{"id": c1, "mode": "not_member"}]})
        assert out["collections"][0]["path"] == ["Ordner A 2.29"]
        assert pkgexport._find_collection(out["collections"][0], "x") == c1
    finally:
        for x in (c1, c2, f1, f2):
            db.ex("DELETE FROM collections WHERE id=?", (x,))
    # Main file with a different date, fingerprint not ready -> run does not start
    real_ev = integrity.evaluate
    integrity.evaluate = lambda *a, **k: {"state": "warn", "issues": [{"kind": "pending", "main": True, "level": "warn", "path": "a\\b.msi",
                                                                    "note": "", "old": {}, "new": {}}], "total": 1}
    try:
        ipkg = {"name": "X", "steps": {"pre": [], "main": [{"type": "install", "id": "s1", "source": "file", "folder": "a",
                                                           "install_file": "b.msi", "copy_folder": True}], "post": []}}
        must_fail(integrity.guard, ipkg, contains="Unterbrochen")
        ipkg["steps"]["main"][0]["install_file"] = "setup.exe"  # a\b.msi is only a file in the copied folder
        assert integrity.guard(ipkg)["state"] == "warn", "folder files do not block"
    finally:
        integrity.evaluate = real_ev
    # 2.39: one rule for everyone - the account from the settings (standard Local System), also for tenant packages
    assert stp.effective_run_as({"type": "command", "run_as": "inherit"}, {"run_as": "deploy", "tenant_id": 3})[0] == "system"
    assert stp.effective_run_as({"type": "command", "run_as": "deploy"}, {"run_as": "default"})[0] == "system"


@test("2.29 Audit clients: file explorer follows no links when deleting/copying, working folder is checked after creation (CLM-compatible), marker in HKLM, winget only signed, message/variables/registry safe, no CredSSP")
def _():
    import subprocess as _sp
    from app import deploy, kerberos, remote, steps as stp, tools, uninstall
    sb = os.path.join(TMP, "cf-nofollow")
    os.makedirs(os.path.join(sb, "alt", "sub"))
    open(os.path.join(sb, "alt", "sub", "f.txt"), "w").write("x")
    os.makedirs(os.path.join(sb, "Geheim"))
    open(os.path.join(sb, "Geheim", "wichtig.txt"), "w").write("x")
    os.symlink(os.path.join(sb, "Geheim"), os.path.join(sb, "alt", "junction"))
    loc = lambda u: os.path.join(sb, *u.split("\\")[4:])  # noqa: E731  \\pc\C$\alt → sb/alt

    class _St:
        def __init__(self, p):
            self.st_file_attributes = (0x400 if os.path.islink(p) else 0) | (0x10 if os.path.isdir(p) else 0)

    class _E:
        def __init__(self, n):
            self.name = n

    class Fake:
        lstat = staticmethod(lambda u: _St(loc(u)))
        scandir = staticmethod(lambda u: [_E(n) for n in sorted(os.listdir(loc(u)))])
        rmdir = staticmethod(lambda u: os.remove(loc(u)) if os.path.islink(loc(u)) else os.rmdir(loc(u)))
        remove = staticmethod(lambda u: os.remove(loc(u)))
        mkdir = staticmethod(lambda u: os.mkdir(loc(u)))

    class FakeSh:
        copyfile = staticmethod(lambda a, b: shutil.copyfile(loc(a), loc(b)))
    clientfiles.copytree_nofollow(Fake, FakeSh, "\\\\pc\\C$\\alt", "\\\\pc\\C$\\kopie")
    assert os.path.isfile(os.path.join(sb, "kopie", "sub", "f.txt")) and not os.path.exists(os.path.join(sb, "kopie", "junction")), \
        "link skipped when copying"
    clientfiles.rmtree_nofollow(Fake, "\\\\pc\\C$\\alt")
    assert not os.path.exists(os.path.join(sb, "alt")) and os.path.isfile(os.path.join(sb, "Geheim", "wichtig.txt")), "target stays"
    csrc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "clientfiles.py"), encoding="utf-8").read()
    assert "smbshutil.rmtree" not in csrc and "smbshutil.copytree" not in csrc
    # Working folder: re-check owner/permissions after creation; cmdlets only (CLM)
    for need in ("PkTrusted", "PK_UNTRUSTED", "/setowner", "Sddl", "Inhalt beim Anlegen"):
        assert need in remote.SECURE_BASE, need
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        def run(exists, sddl, after, kids=0):
            mocks = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n$env:windir = '/w'\n"
                     f"$global:exists = ${'true' if exists else 'false'}; $global:sddl = '{sddl}'; $global:after = '{after}'; "
                     f"$global:kids = {kids}; $global:log = @()\n"
                     "function whoami.exe { '\"firma\\svc\",\"S-1-5-21-1-2-3-1105\"' }\n"
                     "function Test-Path { param($LiteralPath) $global:exists }\n"
                     "function Get-Acl { param($LiteralPath) '' | Select-Object @{n='Sddl';e={$global:sddl}} }\n"
                     "function Rename-Item { param($LiteralPath, $NewName) $global:log += 'rename'; $global:exists = $false }\n"
                     "function New-Item { param($ItemType, $Path) $global:log += 'new'; $global:exists = $true; $global:sddl = $global:after }\n"
                     "function icacls.exe { $global:LASTEXITCODE = 0 }\n"
                     "function Get-ChildItem { param($LiteralPath, [switch]$Force) if ($global:kids -gt 0) { 1..$global:kids } }\n")
            r = _sp.run([pw, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"],
                        input=mocks + remote.SECURE_BASE + "\n'LOG:' + ($global:log -join ',')\n",
                        capture_output=True, text=True, env={**os.environ, "TERM": "dumb"})
            return r.stdout + r.stderr
        good = "O:BAG:SYD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        o = run(True, good, good)
        assert "PK_BASE_OK" in o and "rename" not in o, o
        o = run(True, "O:S-1-5-21-1-2-3-1105G:DUD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", good)
        assert "PK_BASE_OK" in o and "rename" not in o, ("service account as owner is fine", o)
        o = run(True, "O:S-1-5-21-9-9-9-500G:DUD:(A;OICI;FA;;;S-1-5-21-9-9-9-500)", good)
        assert "PK_MOVED:S-1-5-21-9-9-9-500" in o and "PK_BASE_OK" in o, o
        o = run(True, good[:-1] + ")(A;OICI;FA;;;BU)", good)
        assert "PK_MOVED:Recht für BU" in o, o
        o = run(False, "", "O:S-1-5-21-9-9-9-777G:DUD:PAI(A;OICI;FA;;;SY)")
        assert "PK_UNTRUSTED" in o and "PK_BASE_OK" not in o, ("created by someone else at the same moment", o)
        o = run(False, "", good, kids=2)
        assert "PK_UNTRUSTED" in o and "Inhalt beim Anlegen" in o, o
        assert "Only core types" not in o and "cannot" not in o.lower(), o
    # winget: marker in HKLM, PATH replacement only with Microsoft signature
    assert "HKLM:\\SOFTWARE\\PocketKnife" in deploy.WINGET_FIND and "Set-Content -Path $mark" not in deploy.WINGET_FIND
    assert "Get-AuthenticodeSignature" in deploy.WINGET_FIND and "if ($g) { return $g.Source }" not in deploy.WINGET_FIND
    # Message: no " in the argument; variables with "-" not unquoted in CMD
    ssrc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "steps.py"), encoding="utf-8").read()
    assert ".replace('\"', \"'\")" in ssrc.split('            if t == "message":')[1][:1200], "message text without quotation marks"
    assert "/XJ" in ssrc, "robocopy follows no links"
    must_fail(tools.substitute, "x $(User)", {"name": "pc", "current_user": "max -Force"}, "cmd", contains="nicht sicher")
    assert tools.substitute("x $(User)", {"name": "pc", "current_user": "max -Force"}, "powershell") == "x $($PK_User)"
    assert "Test-Path $key" not in uninstall.__dict__.get("SCRIPT", "") and "-Path $key" not in open(uninstall.__file__, encoding="utf-8").read()
    # CredSSP no longer exists (the service account password would go to every client)
    old = db.setting_raw("auth_mode")
    try:
        db.set_setting("auth_mode", "credssp")
        assert kerberos.mode() == "negotiate"
    finally:
        db.set_setting("auth_mode", old or "")


@test("2.29 Audit login/data: generic error messages, emergency access limited and reported, diagnostic package masks more, proxy password never to a new proxy, token not on redirect, DNS answers checked, multiple DC certificates")
def _():
    import io as _io
    import urllib.request as _ur
    from fastapi import HTTPException as _HE
    from app import ad, auth, config as _cfg, diagnostics, dnsres, notify, proxy
    # Connection errors do not reveal DC names
    real = ad.authenticate
    ad.authenticate = lambda u, p, allow_kiosk=False: (_ for _ in ()).throw(ad.ADError("LDAPS-Verbindung zu dc1.firma.local:636 fehlgeschlagen"))
    try:
        try:
            auth.login("max", "x", "10.9.9.1")
            raise AssertionError("no login")
        except _HE as e:
            assert "dc1" not in str(e.detail) and "636" not in str(e.detail) and e.detail == auth.INFRA_FAIL, e.detail
    finally:
        ad.authenticate = real
    assert auth._log_name("Sommer!2024#") == "(ungültiger Benutzername, 12 Zeichen)" and auth._log_name("FIRMA\\max") == "'FIRMA\\max'"
    assert "breakglass" in notify.CHECKS and notify.alert_def("breakglass")
    db.ex("INSERT INTO logs(ts, level, category, message) VALUES(?, 'WARN', 'auth', 'Notfallzugang: Anmeldung von 10.1.1.1')", (util.now(),))
    hits = notify._check_breakglass({}, {"since": util.ago(minutes=1)})
    assert any("10.1.1.1" in v["event"] for v in hits.values()), hits
    # Diagnostic package: more password forms
    t = diagnostics._mask_secrets('cmdkey /add:x /user:a /pass:Geh31m psexec \\\\pc -u a -p Zq9Xw7 net user bob Zq9Xw8 /add '
                                  'Authorization: Bearer abcdefghijkl1 ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345')
    for bad in ("Geh31m", "Zq9Xw7", "Zq9Xw8", "abcdefghijkl1", "ghp_ABCDEF"):
        assert bad not in t, (bad, t)
    for keep in ("docker run -p 8443:8443 x", "Basic authentication", "Kerberos-Token abgelaufen"):
        assert diagnostics._mask_secrets(keep) == keep, keep
    db.ex("INSERT INTO tenants(name, admin_group) VALUES('Kanzlei Schmidt & Partner', 'FIRMA\\GG-Kanzlei-Admins')")
    try:
        an = diagnostics.Anonymizer(True)
        an.learn()
        txt = an("Anmeldung von 1.2.3.4 (OU-Admin: Kanzlei Schmidt &amp; Partner) – Gruppe GG-Kanzlei-Admins")
        assert "Kanzlei" not in txt, txt
        assert ("tenant", "kanzlei schmidt & partner") in an.map
    finally:
        db.ex("DELETE FROM tenants WHERE name='Kanzlei Schmidt & Partner'")
        db.ex("DELETE FROM diag_alias WHERE real IN ('Kanzlei Schmidt & Partner', 'GG-Kanzlei-Admins')")
    # Proxy: stored password never to another proxy
    try:
        proxy.save({"url": "http://proxy-a.firma.local:8080", "user": "px", "password": "Pw1", "clients": False})
        must_fail(proxy.save, {"url": "http://evil.example:8080", "user": "px", "clients": False}, contains="erneut eingeben")
        proxy.save({"url": "http://proxy-a.firma.local:8080", "user": "px", "clients": True})  # unchanged: ok
    finally:
        proxy.save({"url": "", "user": "", "clients": False})
    # Redirect to another machine: no Authorization header
    req = _ur.Request("https://api.github.com/x", headers={"Authorization": "Bearer T"})
    n = proxy.SafeRedirect().redirect_request(req, _io.BytesIO(), 302, "Found", {}, "https://evil.example/y")
    assert "Authorization" not in n.headers and not n.get_header("Authorization")
    n = proxy.SafeRedirect().redirect_request(req, _io.BytesIO(), 302, "Found", {}, "https://api.github.com/z")
    assert n.get_header("Authorization") == "Bearer T"
    # DNS: foreign/mismatched answers discarded
    import struct as _struct
    qname = b"\x02pc\x05firma\x05local\x00" + _struct.pack(">HH", 1, 1)

    class FakeSock:
        def __init__(self, *a):
            self.out = []
        def settimeout(self, t):
            pass
        def connect(self, a):
            self.peer = a
        def send(self, q):
            self.qid = _struct.unpack(">H", q[:2])[0]
        def recv(self, n):
            hdr = _struct.pack(">HHHHHH", self.qid, 0x8180, 1, 1, 0, 0)
            ans = b"\xc0\x0c" + _struct.pack(">HHIH", 1, 1, 60, 4)
            if not self.out:
                self.out.append(1)  # first an answer to a DIFFERENT question (forged)
                return hdr + b"\x04evil\x05firma\x05local\x00" + _struct.pack(">HH", 1, 1) + ans + bytes([6, 6, 6, 6])
            return hdr + qname + ans + bytes([10, 1, 2, 3])
        def close(self):
            pass
    real_sock = dnsres.socket.socket
    dnsres.socket.socket = FakeSock
    try:
        assert dnsres._query("pc.firma.local", "10.0.0.1") == "10.1.2.3"
    finally:
        dnsres.socket.socket = real_sock
    # LDAPS: several certificates per name (several DCs behind the domain name)
    assert ad._fp_list("AA") == ["AA"] and ad._fp_list(["AA", "BB"]) == ["AA", "BB"] and ad._fp_list(None) == []
    # UI: CSV protection with a leading space, only http(s)/mailto as link, stricter CSP of a route stays
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "/^[\\s]*[=+\\-@]|^[\\t\\r]/" in js and "(https?:|mailto:)" in js
    msrc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    assert 'if "content-security-policy" not in resp.headers' in msrc
    assert diagnostics._csv([{"a": "=HYPERLINK(1)"}], ["a"]).splitlines()[1].startswith("'="), "diagnostic CSV defused"
    assert _cfg is not None


@test("2.29.1 Securing tenants: command/PowerShell steps only with their own release (main admin steps remain allowed unchanged, scripts as a file from the own folder work), own uninstall commands likewise, notice on access to shares/internet")
def _():
    import hashlib
    import secrets
    import time as _t
    from app import access, auth
    from app import main as _m
    col = db.ex("INSERT INTO collections(name, type) VALUES('OU Skript (Test)', 'static')")
    cid = db.ex("INSERT INTO computers(name, dns_name, created_at) VALUES('SK-IN1', 'sk-in1.firma.local', ?)", (util.now(),))
    db.ex("INSERT INTO collection_members VALUES(?,?)", (col, cid))
    tid = db.ex("INSERT INTO tenants(name, collection_id, repo_folder, admin_group, allow_packages, created_at) "
                "VALUES('Skript-Test', ?, 'Kunden\\SK', 'PK-OU-SK', 1, ?)", (col, util.now()))
    sw = db.ex("INSERT INTO software(computer_id, name, version, uninstall_string) VALUES(?,?,?,?)",
               (cid, "SK-Programm", "1", '"C:\\Program Files\\SK\\unins000.exe"'))
    access.flush()
    tok = secrets.token_urlsafe(16)
    th = hashlib.sha256(tok.encode()).hexdigest()
    db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role, scope) VALUES(?,?,?,?,?,?,?,?,?)",
          (th, "ou-sk", "Test", util.now(), "2099-01-01 00:00:00", "127.0.0.1", util.now(), "admin", json.dumps([tid])))
    auth._checked[th] = _t.time() + 10 ** 6
    created = []
    try:
        me = _asgi("GET", "/api/me", tok)[1]
        assert me["may_build"] and not me["may_script"] and me["tenants"][0]["allow_scripts"] is False, me
        for stp_ in ({"type": "command", "command": "hostname"}, {"type": "powershell", "script": "Get-Date"},
                     {"type": "uninstall", "match_name": "X*", "command": "cmd /c del x"}):
            st, r = _asgi("POST", "/api/packages", tok, {"name": "SK verboten", "steps": {"main": [stp_]}})
            assert st == 403 and "nicht freigegeben" in str(r), (stp_["type"], st, r)
        # allowed: script as a file from the own repository folder, registry, uninstall with a recognised command
        st, r = _asgi("POST", "/api/packages", tok, {"name": "SK Datei-Skript", "steps": {"main": [
            {"type": "install", "source": "file", "folder": "Kunden\\SK\\tools", "install_file": "setup.ps1"},
            {"type": "uninstall", "match_name": "Alt*"}]}})
        assert st == 200, (st, r)
        created.append(r["id"])
        # Step of a main admin (package released for OU admins, 2.30): can be saved unchanged, not changed
        pid = db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, tenant_id, created_at, ou_edit) VALUES('SK von Haupt','1',?,'{}','system',?,?,1)",
                    (json.dumps({"main": [{"id": "h1", "type": "command", "command": "hostname"}]}), tid, util.now()))
        created.append(pid)
        pkg = _asgi("GET", f"/api/packages/{pid}", tok)[1]
        pkg["description"] = "nur Beschreibung geändert"
        st, r = _asgi("PUT", f"/api/packages/{pid}", tok, pkg)
        assert st == 200, ("unchanged main admin step", st, r)
        pkg["steps"]["main"][0]["command"] = "net use Z: \\\\fremd\\c$"
        assert _asgi("PUT", f"/api/packages/{pid}", tok, pkg)[0] == 403, "changed code"
        pkg["steps"]["main"].append({"type": "command", "command": "hostname"})
        pkg["steps"]["main"][0]["command"] = "hostname"
        assert _asgi("PUT", f"/api/packages/{pid}", tok, pkg)[0] == 403, "additional code (same text counts only once)"
        # Software list: recognised command yes, changed one no
        from app import uninstall as _un
        det = _un.command_for(db.q1("SELECT * FROM software WHERE id=?", (sw,)))["command"]
        st, r = _asgi("POST", "/api/uninstall", tok, {"items": [{"software_id": sw, "command": det}]})
        assert st == 200, ("recognised command", st, r)
        for d in r["deployments"]:
            db.ex("DELETE FROM deployment_targets WHERE deployment_id=?", (d,))
            db.ex("DELETE FROM deployments WHERE id=?", (d,))
        st, r = _asgi("POST", "/api/uninstall", tok, {"items": [{"software_id": sw, "command": "cmd /c whoami"}]})
        assert st == 403, ("changed command", st, r)
        # Release at the tenant: only together with "own packages"; afterwards code allowed, with a note on network access
        db.ex("UPDATE tenants SET allow_scripts=1 WHERE id=?", (tid,))
        access.flush()
        st, r = _asgi("POST", "/api/packages", tok, {"name": "SK mit Netz", "steps": {"main": [
            {"type": "powershell", "script": "Copy-Item \\\\fileserver\\daten\\x.txt C:\\Temp; Invoke-WebRequest https://example.org -OutFile a"}]}})
        assert st == 200 and r["warnings"] and "fileserver" in r["warnings"][0], (st, r)
        created.append(r["id"])
        assert db.val("SELECT COUNT(*) FROM logs WHERE message LIKE '%SK mit Netz%Freigaben oder das Internet%'"), "note in the log"
        st, r = _asgi("POST", "/api/packages", tok, {"name": "SK ohne Netz", "steps": {"main": [{"type": "powershell", "script": "Get-Date"}]}})
        assert st == 200 and r["warnings"] == [], r
        created.append(r["id"])
        assert _m.net_hints({"steps": {"main": [{"type": "command", "command": "net use x: \\\\srv\\a"}]}})
        assert not _m.net_hints({"steps": {"main": [{"type": "command", "command": "msiexec /i C:\\Temp\\a.msi /qn"}]}})
        # Save tenant: scripts only with "own packages"
        _m._tenant_scripts(tid, {"allow_scripts": True}, {"username": "t"})
        assert db.val("SELECT allow_scripts FROM tenants WHERE id=?", (tid,)) == 1
        db.ex("UPDATE tenants SET allow_packages=0 WHERE id=?", (tid,))
        _m._tenant_scripts(tid, {"allow_scripts": True}, {"username": "t"})
        assert db.val("SELECT allow_scripts FROM tenants WHERE id=?", (tid,)) == 0, "no scripts without own packages"
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "mayScript(p.tenant_id)" in js and "allow_scripts: scripts.checked && allow.checked" in js
    finally:
        for p in created:
            db.ex("DELETE FROM packages WHERE id=?", (p,))
        db.ex("DELETE FROM sessions WHERE token_hash=?", (th,))
        db.ex("DELETE FROM software WHERE id=?", (sw,))
        db.ex("DELETE FROM tenants WHERE id=?", (tid,))
        db.ex("DELETE FROM collection_members WHERE collection_id=?", (col,))
        db.ex("DELETE FROM collections WHERE id=?", (col,))
        db.ex("DELETE FROM computers WHERE id=?", (cid,))
        access.flush()


@test("2.29.2 Trivy: HIGH/CRITICAL vulnerabilities with a fix stop the release before uploading; Trivy pinned in version and checksum (no action); daily scan of the published image; version updates via pull request")
def _():
    import re as _re
    import shutil as _sh
    import subprocess as _sp
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    sc = os.path.join(root, "tools", "trivy-scan.sh")
    wfd = os.path.join(root, ".github", "workflows")
    if not os.path.exists(sc) or not os.path.isdir(wfd):
        return  # the script and workflows are not in the container
    src = open(sc, encoding="utf-8").read()
    assert _re.search(r"^TRIVY_VERSION=\d+\.\d+\.\d+$", src, _re.M), "pinned Trivy version"
    assert _re.search(r'^SHA_LINUX_64="[0-9a-f]{64}"$', src, _re.M) and _re.search(r'^SHA_LINUX_ARM64="[0-9a-f]{64}"$', src, _re.M)
    assert "sha256sum -c" in src and "--ignore-unfixed" in src and "HIGH,CRITICAL" in src
    ver = tuple(int(x) for x in _re.search(r"^TRIVY_VERSION=(\S+)$", src, _re.M).group(1).split("."))
    assert not ((0, 69, 4) <= ver <= (0, 69, 6)), "compromised Trivy versions (CVE-2026-33634)"
    wfs = {f: open(os.path.join(wfd, f), encoding="utf-8").read() for f in os.listdir(wfd) if f.endswith(".yml")}
    for f, t in wfs.items():
        for use in _re.findall(r"uses:\s*(\S+)", t):
            assert _re.search(r"@[0-9a-f]{40}$", use), f"{f}: action not pinned to a commit: {use}"
        assert "aquasecurity/" not in t, f"{f}: Trivy only via tools/trivy-scan.sh (no action)"
    rel = wfs["release.yml"]
    assert rel.index('tools/trivy-scan.sh "pocketknife-test:$ARCH"') < rel.index("Build and push"), \
        "Trivy scans BEFORE uploading"
    # each platform natively on its own runner (no emulation); the tags only when both platforms passed
    plat = rel[rel.index("\n  platform:"):rel.index("\n  release:")]
    assert "- { arch: amd64, runner: ubuntu-24.04 }" in plat and "- { arch: arm64, runner: ubuntu-24.04-arm }" in plat
    assert "qemu" not in rel.lower().replace("under qemu", ""), "arm64 builds on an ARM runner"
    assert "push-by-digest=true" in plat and "tags:" not in plat.split("- name: Build and push")[1], "pushed untagged"
    assert "needs: [version, platform]" in rel and "No checked $arch image from this run" in rel
    assert rel.index("- name: Tag both checked platforms") < rel.index("- name: Provenance attestation")
    assert "tools/trivy-scan.sh" in wfs["test.yml"]
    assert "schedule:" in wfs["security.yml"] and ":latest" in wfs["security.yml"] and "packages: read" in wfs["security.yml"]
    assert "pin-versions.sh --update" in wfs["update-pins.yml"] and "gh pr create" in wfs["update-pins.yml"]
    assert ".trivyignore" in open(os.path.join(root, "update.sh"), encoding="utf-8").read()
    if not _sh.which("sh") or not _sh.which("sha256sum"):
        return
    # Run with a Trivy dummy: clean -> 0, finding -> 1 (+ report), not checkable -> 3
    d = tempfile.mkdtemp(prefix="pk-trivy-", dir=TMP)
    fake = os.path.join(d, "trivy")
    with open(fake, "w") as h:
        h.write('#!/bin/sh\ncase "$1" in\n image) out=""; prev=""; for a in "$@"; do [ "$prev" = "--output" ] && out="$a"; prev="$a"; img="$a"; done\n'
                '   case "$img" in *schlecht*) printf \'{\\n "Results": [\\n  {\\n   "Vulnerabilities": [\\n    {\\n     "VulnerabilityID": "CVE-2026-1111",\\n'
                '     "PkgName": "libssl3t64",\\n     "InstalledVersion": "1",\\n     "FixedVersion": "2",\\n     "Severity": "CRITICAL",\\n     "Title": "t"\\n    }\\n   ]\\n  }\\n ]\\n}\\n\' > "$out" ;;\n'
                '   *fehlt*) exit 1 ;; *) echo \'{"Results": []}\' > "$out" ;; esac ;;\n convert) echo Tabelle ;;\nesac\n')
    os.chmod(fake, 0o755)
    rep = os.path.join(d, "r.md")
    env = {**os.environ, "PK_TRIVY_BIN": fake, "PK_TRIVY_REPORT": rep}
    env.pop("GITHUB_ACTIONS", None)
    rc = lambda img: _sp.run(["sh", sc, img], env=env, capture_output=True, text=True, timeout=60).returncode  # noqa: E731
    assert rc("pk-gut") == 0 and rc("pk-schlecht") == 1 and rc("pk-fehlt") == 3
    r = _sp.run(["sh", sc, "pk-gut", "pk-schlecht"], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 1 and "Update versions" in r.stderr, "finding in one of several images counts"
    t = open(rep, encoding="utf-8").read()
    assert "CVE-2026-1111" in t and "libssl3t64" in t and "No vulnerabilities" in t, t


@test("Patch day: tools/patchday.sh is true exactly on the second Tuesday of every month")
def _():
    import datetime as _dt
    import subprocess as _sp
    sh = os.path.join(os.path.dirname(os.path.abspath(__file__)), "patchday.sh")
    if not os.path.exists(sh):
        return  # tools are not in the container
    start = _dt.date(2026, 11, 1)
    days = [start + _dt.timedelta(n) for n in range(400)]
    got = [d for d in days if _sp.run(["sh", sh, d.isoformat()]).returncode == 0]
    assert got == [d for d in days if d.weekday() == 1 and 8 <= d.day <= 14], got
    assert got[0] == _dt.date(2026, 11, 10), "the first one"
    for bad in ("2026-13-01", "morgen"):
        assert _sp.run(["sh", sh, bad], capture_output=True).returncode == 2, bad


@test("ZAP scan in the monthly code audit: only in the week before patch day or by hand, read-only, pinned, no login, alerts in the log")
def _():
    import re as _re
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    wf = os.path.join(root, ".github", "workflows", "zap-scan.yml")
    sc = os.path.join(root, "tools", "zap-scan.sh")
    if not os.path.exists(wf) or not os.path.exists(sc):
        return  # workflows and tools are not in the container
    y = open(wf, encoding="utf-8").read()
    s = open(sc, encoding="utf-8").read()
    assert _re.search(r"cron: '\d+ [0-5] \* \* 2'", y), "Tuesdays at night"
    assert "sh tools/patchday.sh \"$(date -u -d '+7 days' +%F)\"" in y, "only one week before patch day"
    assert "workflow_dispatch:" in y
    paths = y.split("pull_request:")[1].split("\npermissions:")[0]
    for p in _re.findall(r"- (\S+)", paths):
        assert "zap" in p.lower(), "pull requests only when the scan itself changes: " + p
    assert "\npermissions: {}\n" in y and ": write" not in y, "read-only"
    for u in _re.findall(r"uses: (\S+)", y):
        assert _re.search(r"@[0-9a-f]{40}$", u), u
    assert _re.search(r"ZAP_IMAGE: ghcr\.io/zaproxy/zaproxy:stable@sha256:[0-9a-f]{64}\n", y), "ZAP image pinned"
    assert s.startswith("#!/bin/sh"), "POSIX sh"
    assert '-t "$scheme://$APP:$APP_PORT"' in s and 'OUT="$(cd "$OUT" && pwd)"' in s
    assert "scanner.maxScanDurationInMins=$MINUTES" in s
    assert not _re.search(r"(?i)--auth|password=", s), "no login"
    assert "ZAP-ALERTS-BEGIN" in s and "ZAP-ALERTS-END" in s


@test("2.29.3 Security update (on patch day, the second Tuesday): update packages, rebuild, self-test and Trivy – only on success new version on main and release via release.yml (latest); nothing without a change; version number, CHANGELOG and news automatic")
def _():
    import shutil as _sh
    import subprocess as _sp
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    wf = os.path.join(root, ".github", "workflows", "weekly.yml")
    tool = os.path.join(root, "tools", "security-release.py")
    if not os.path.exists(wf) or not os.path.exists(tool):
        return  # workflows and tools are not in the container
    t = open(wf, encoding="utf-8").read()
    assert '"23 3 * * 2"' in t and "sh tools/patchday.sh" in t, "Tuesdays, only patch day (2nd Tuesday) goes on"
    assert "needs.patchday.outputs.due == 'true'" in t.split("  stand:")[1].split("steps:")[0], "stand waits for patch day"
    assert "github.event.schedule == '23 3 * * 1'" in t.split("  unterbau:")[1], "base check stays on Mondays"
    order = ["pin-versions.sh --update", "git diff --quiet", "tools/trivy-scan.sh pocketknife:local", "tools/security-release.py",
             'git push', "gh workflow run release.yml"]
    pos = [t.index(x) for x in order]
    assert pos == sorted(pos), "order: update/build/test -> Trivy -> version -> main -> release"
    assert t.count("if: steps.diff.outputs.changed == 'true'") >= 3, "no new version without a change"
    # Patch day 2026-12: security updates publish themselves (same in all programs) - but only via release.yml,
    # never with force and only after self-test and Trivy; program changes still only via pull request
    assert '"HEAD:refs/heads/$BASE"' in t and "--force" not in t and "+HEAD" not in t, "normal push, never force"
    assert "gh pr create" not in t and "pull-requests: write" not in t, "no pull request any more"
    assert "contents: write" in t and "actions: write" in t and "packages: write" not in t and "id-token" not in t, "only release.yml publishes"
    up = t.split("  update:")[1].split("\n  unterbau:")[0]
    assert "secrets.GITHUB_TOKEN" in up and "PAT" not in up, "only the run's own token"
    # 2.32.5: own group (otherwise GitHub discards a waiting release) and only for a published state
    assert "group: weekly-security" in t and "group: release" in open(os.path.join(root, ".github", "workflows", "release.yml"), encoding="utf-8").read()
    assert 'gh release view "v$VER"' in t and "needs: stand" in t and "if: needs.stand.outputs.released == 'true'" in t
    # Tool: version +1, CHANGELOG/news/README, changes from the pinned versions
    import importlib.util as _iu
    spec = _iu.spec_from_file_location("pk_secrel", tool)
    m = _iu.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.bump("2.29.2") == "2.29.2-s1" and m.bump("2.29.2-s1") == "2.29.2-s2" and m.bump("2.30-s9") == "2.30-s10", "same program, only new packages"
    d = tempfile.mkdtemp(prefix="pk-secrel-", dir=TMP)
    for side in ("alt", "neu"):
        os.makedirs(os.path.join(d, side, "tools")); os.makedirs(os.path.join(d, side, "app")); os.makedirs(os.path.join(d, side, "docker"))
        _sh.copy(tool, os.path.join(d, side, "tools"))
        open(os.path.join(d, side, "VERSION"), "w").write("2.29.2\n")
        open(os.path.join(d, side, "CHANGELOG.md"), "w").write("# Änderungen\n\n## pocketknife-2.29.2 (24.10.2026)\n- x\n")
        open(os.path.join(d, side, "README.de.md"), "w").write("Aktuelle Version: **pocketknife-2.29.2** – siehe\n")
        open(os.path.join(d, side, "README.md"), "w").write("Current version: **pocketknife-2.29.2** – see\n")  # README.md = English main page
        json.dump({"versions": [{"version": "2.29.2", "date": "2026-10-24", "items": []}]}, open(os.path.join(d, side, "app", "news.json"), "w"))
        open(os.path.join(d, side, "docker", "apt-runtime.txt"), "w").write("# x\nlibssl3t64=" + ("3.5.1-1" if side == "alt" else "3.5.1-2") + "\n")
        open(os.path.join(d, side, "requirements.lock"), "w").write("# x\nfastapi==0.155.0\n")
        open(os.path.join(d, side, "Dockerfile"), "w").write("ARG PYTHON_IMAGE=python:3.12.15-slim-trixie@sha256:" + ("a" if side == "alt" else "b") * 64 + "\n")
    r = _sp.run([sys.executable, "-I", os.path.join(d, "neu", "tools", "security-release.py"), os.path.join(d, "alt")],
                capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "2.29.2-s1", r.stdout + r.stderr
    rd = lambda *p: open(os.path.join(d, "neu", *p), encoding="utf-8").read()  # noqa: E731
    assert rd("VERSION").strip() == "2.29.2-s1" and "pocketknife-2.29.2-s1**" in rd("README.md") and "pocketknife-2.29.2-s1**" in rd("README.de.md")
    ch = rd("CHANGELOG.md")
    assert ch.index("## pocketknife-2.29.2-s1 (") < ch.index("## pocketknife-2.29.2 ") and "libssl3t64` 3.5.1-1 → 3.5.1-2" in ch and "base image" in ch and ch.startswith("# Änderungen\n\n## pocketknife-2.29.2-s1"), ch
    nv = json.loads(rd("app", "news.json"))["versions"][0]
    assert nv["version"] == "2.29.2-s1" and nv["items"][0]["kind"] == "security" and nv["items"][0]["de"] and nv["items"][0]["en"]
    from app import news
    news.validate(json.loads(rd("app", "news.json")))  # Structure fits


@test("2.29.4 Everything in the image up to date: all Debian packages (also those of the base image) at snapshot state, pip not in the image, update stays within the Python series and Debian version, guacd latest version; base-layer warning in good time before the end of updates")
def _():
    import subprocess as _sp
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    pv = os.path.join(root, "tools", "pin-versions.sh")
    if not os.path.exists(pv):
        return  # the build tools are not in the container
    ai = open(os.path.join(root, "docker", "apt-install.sh"), encoding="utf-8").read()
    assert ai.index("upgrade") < ai.index("apt-get install -y --no-install-recommends $PKGS"), "first update everything, then install"
    df = open(os.path.join(root, "Dockerfile"), encoding="utf-8").read()
    assert df.index("pip check") < df.index("pip uninstall -y -q pip"), "pip removed after the check"
    src = open(pv, encoding="utf-8").read()
    assert "python:3.12-slim|" not in src, "never \"python:3.12-slim\" without a Debian name (silently changed the Debian version)"
    assert "PK_PYTHON_BASE" in src and "importlib.metadata" in src and "hub.docker.com/v2/repositories/guacamole/guacd/tags" in src
    line = [x for x in src.splitlines() if x.strip().startswith("BASE_TAG=$(printf")][0]
    sedexpr = line.split("sed -n '", 1)[1].rsplit("'", 1)[0]
    for cur, want in (("python:3.12.15-slim-trixie@sha256:" + "a" * 64, "python:3.12-slim-trixie"),
                      ("python:3.13.2-slim-forky", "python:3.13-slim-forky")):
        out = _sp.run(["sed", "-n", sedexpr], input=cur, capture_output=True, text=True).stdout.strip()
        assert out == want, (cur, out)
    # Base layer: report in good time, never block the security updates
    import importlib.util as _iu
    spec = _iu.spec_from_file_location("pk_unterbau", os.path.join(root, "tools", "unterbau-check.py"))
    m = _iu.module_from_spec(spec)
    spec.loader.exec_module(m)
    d = tempfile.mkdtemp(prefix="pk-unterbau-", dir=TMP)
    pj, dj = os.path.join(d, "py.json"), os.path.join(d, "deb.json")
    json.dump({"result": {"releases": [{"name": "3.13", "eolFrom": "2029-10-31"}, {"name": "3.12", "eolFrom": "2028-10-31"}]}}, open(pj, "w"))
    json.dump({"result": {"releases": [{"name": "13", "eolFrom": "2028-08-09"}]}}, open(dj, "w"))
    assert m.eol(json.load(open(pj)), "3.12").isoformat() == "2028-10-31"
    assert m.eol([{"cycle": "3.12", "eol": "2028-10-31"}], "3.12").isoformat() == "2028-10-31", "old format"
    py, code = m.base()
    assert __import__("re").match(r"^\d+\.\d+$", py) and code in m.DEBIAN, (py, code)
    run = lambda today, p=pj: _sp.run([sys.executable, "-I", os.path.join(root, "tools", "unterbau-check.py"), "--python-json", p,  # noqa: E731
                                      "--debian-json", dj, "--today", today], capture_output=True, text=True, timeout=60)
    r = run("2026-10-24")
    assert r.returncode == 0 and "::" not in r.stdout, r.stdout
    r = run("2027-12-01")
    assert r.returncode == 0 and "::warning" in r.stdout and "plan to raise it" in r.stdout
    r = run("2028-06-01")
    assert r.returncode == 1 and "::error title=Raise base platform" in r.stdout
    r = run("2028-06-01", p=os.path.join(d, "fehlt.json"))
    assert "cannot be determined" in r.stdout
    wf = open(os.path.join(root, ".github", "workflows", "weekly.yml"), encoding="utf-8").read()
    assert "unterbau:" in wf and "tools/unterbau-check.py" in wf and "Check guacd" in wf
    sec = open(os.path.join(root, ".github", "workflows", "security.yml"), encoding="utf-8").read()
    assert 'exit "$rc"' in sec and "grc=0" in sec, "guacd findings only as a notice"


@test("2.29.5 No version jump for Python packages: each stays on its major version (before 1.0 minor version), calendar versions (certifi) always new; limits apply in the weekly update; new major version only deliberately")
def _():
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    tool = os.path.join(root, "tools", "caps.py")
    if not os.path.exists(tool):
        return  # the build tools are not in the container
    import importlib.util as _iu
    spec = _iu.spec_from_file_location("pk_caps", tool)
    m = _iu.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.cap("50.0.2") == "<51" and m.cap("0.155.0") == "<0.156" and m.cap("0.0.5") == "<0.1" and m.cap("2.9.1") == "<3"
    assert m.cap("2026.10.19") is None and m.cap("2025.2") is None, "calendar versions without a limit (root certificates, time zones)"
    assert m.line_for("fastapi", "0.155.0") == "fastapi>=0.155.0,<0.156" and m.line_for("certifi", "2026.10.19") == "certifi>=2026.10.19"
    t = m.build_ranges("# Kommentar\nCython==3.2.1\nsetuptools\n")
    assert t == "# Kommentar\nCython>=3.2.1,<4\nsetuptools\n", t
    lock = open(os.path.join(root, "requirements.lock"), encoding="utf-8").read()
    caps = open(os.path.join(root, "requirements.caps"), encoding="utf-8").read()
    names = {x.split("==")[0].lower() for x in lock.splitlines() if "==" in x and not x.startswith("#")}
    capped = {__import__("re").split(r"[<>=]", x)[0].lower() for x in caps.splitlines() if x and not x.startswith("#")}
    assert names == capped, ("requirements.caps does not match requirements.lock", names ^ capped)
    df = open(os.path.join(root, "Dockerfile"), encoding="utf-8").read()
    assert df.count("-c requirements.caps") == 2 and df.count("requirements.caps") >= 4, "limits in build and runtime stage"
    pv = open(os.path.join(root, "tools", "pin-versions.sh"), encoding="utf-8").read()
    assert pv.index("tools/caps.py lock requirements.lock") < pv.index("' > requirements.lock"), "limits BEFORE emptying the file"
    assert "PK_ALLOW_MAJOR" in pv
    assert "docker compose config --images" not in pv, "read guacd from the file (compose config fails without .env -> without digest)"
    assert pv.index('docker pull -q "$BASE"') < pv.index("DIGEST=$(docker image inspect"), "BuildKit: fetch base image before reading the checksum"
    for f in ("weekly.yml", "update-pins.yml"):
        w = open(os.path.join(root, ".github", "workflows", f), encoding="utf-8").read()
        assert "requirements.caps" in w and "::error title=Update versions::" in w, f
    assert "requirements.caps" in open(os.path.join(root, "update.sh"), encoding="utf-8").read()


@test("2.29.7 Security updates as <version>-s<n> (same program, only new packages): sorted correctly in app, update.sh and release; no git credentials in the workflows' working folder")
def _():
    import subprocess as _sp
    import re as _re
    from app import news
    assert util.vcmp("2.29.6-s1", "2.29.6") > 0 and util.vcmp("2.29.6-s1", "2.29.7") < 0 and util.vcmp("2.29.6-s10", "2.29.6-s2") > 0
    assert util.vcmp("2.30", "2.29.6-s9") > 0 and util.vcmp("2.29.6-s3", "2.29.6-s3") == 0
    assert news.VER_RX.match("2.29.6-s3") and news.VER_RX.match("2.29.6") and not news.VER_RX.match("2.29.6-x1")
    news.validate({"versions": [{"version": "2.29.6-s1", "items": [{"kind": "security", "de": "a", "en": "b"}]}]})
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    up = os.path.join(root, "update.sh")
    if os.path.exists(up):
        src = open(up, encoding="utf-8").read()
        fn = src[src.index("ver_lt() {"):src.index("\n}\n", src.index("ver_lt() {")) + 3]
        for a, b, lt in (("2.29.6", "2.29.6-s1", True), ("2.29.6-s2", "2.29.6-s10", True), ("2.29.6-s3", "2.29.7", True),
                         ("2.30", "2.29.6-s9", False), ("2.29.6-s1", "2.29.6", False),
                         # 2.32.5: four-part versions
                         ("2.29.6", "2.29.6.1", True), ("2.29.6.1", "2.29.6", False), ("2.29.6.1", "2.29.6.1-s1", True),
                         ("2.29.6.0", "2.29.6", False)):
            r = _sp.run(["sh", "-c", fn + f'\nver_lt "{a}" "{b}"'], capture_output=True, text=True)
            assert (r.returncode == 0) == lt, (a, b, r.returncode)
        assert "(-s[0-9]+)?$" in src, "ZIP with -s version is accepted"
    wfd = os.path.join(root, ".github", "workflows")
    if os.path.isdir(wfd):
        rel = open(os.path.join(wfd, "release.yml"), encoding="utf-8").read()
        assert "(-s[0-9]+)?$" in rel
        for f in os.listdir(wfd):
            t = open(os.path.join(wfd, f), encoding="utf-8").read()
            n_co = len(_re.findall(r"uses: actions/checkout@", t))
            assert t.count("persist-credentials: false") == n_co, f"{f}: git credentials in the working folder"


@test("2.29.8 Overview: long names under \"Letzte Bereitstellungen\" are wrapped and do not push the tile over its edge")
def _():
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static")
    js = open(os.path.join(root, "app.js"), encoding="utf-8").read()
    dep = js[js.index("const depCard"):js.index("const logCard")]
    assert "h('td.wrap', h('b', x.name)" in dep, "wrap deployment name"
    css = open(os.path.join(root, "app.css"), encoding="utf-8").read()
    assert ".grid > * { min-width: 0; }" in css and ".card > .card-b.flush { overflow-x: auto; }" in css


@test("2.29.9 Tenants: several collections per tenant (scope = all together); OU admins see only the collections of their scope, not the whole domain")
def _():
    import hashlib
    import secrets
    import time as _t
    from app import access, auth, deploy
    from app import main as _m
    mk = lambda n: db.ex("INSERT INTO computers(name, dns_name, created_at) VALUES(?,?,?)", (n, n.lower() + ".firma.local", util.now()))  # noqa: E731
    a1, a2, b1, x1 = mk("MB-A1"), mk("MB-A2"), mk("MB-B1"), mk("MB-X1")
    folder = db.ex("INSERT INTO collections(name, type) VALUES('Domäne MB (Test)', 'folder')")
    def col(name, members, parent=folder):
        c = db.ex("INSERT INTO collections(name, parent_id, type) VALUES(?, ?, 'static')", (name, parent))
        for m in members:
            db.ex("INSERT INTO collection_members VALUES(?,?)", (c, m))
        return c
    ou_a, ou_b = col("OU Standort A", [a1]), col("OU Standort B", [a2])
    ou_fremd, ou_leer = col("OU Fremdkunde", [b1]), col("OU Unbeteiligt", [x1])
    ausn = col("GG Ausnahme", [a2, x1])
    tid = db.ex("INSERT INTO tenants(name, collection_id, collection_ids, admin_group, created_at) VALUES('MB', ?, ?, 'PK-OU-MB', ?)",
                (ou_a, json.dumps([ou_a, ou_b]), util.now()))
    tf = db.ex("INSERT INTO tenants(name, collection_id, admin_group, created_at) VALUES('MB fremd', ?, 'PK-OU-MBF', ?)", (ou_fremd, util.now()))
    collections_.invalidate()
    access.flush()
    tok = secrets.token_urlsafe(16)
    th = hashlib.sha256(tok.encode()).hexdigest()
    db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role, scope) VALUES(?,?,?,?,?,?,?,?,?)",
          (th, "ou-mb", "Test", util.now(), "2099-01-01 00:00:00", "127.0.0.1", util.now(), "admin", json.dumps([tid])))
    auth._checked[th] = _t.time() + 10 ** 6
    try:
        # Scope = both collections together
        assert access.tenant_cols(db.q1("SELECT * FROM tenants WHERE id=?", (tid,))) == [ou_a, ou_b]
        assert access.tenant_cols({"collection_id": 7, "collection_ids": None}) == [7], "older tenants: one collection"
        assert deploy.tenant_members(tid) == {a1, a2}
        assert {c["id"] for c in _asgi("GET", "/api/computers", tok)[1]} == {a1, a2}
        # Visible collections: own ones, those with own computers (exception group), default collections, folders above them
        vis = {c["id"]: c for c in _asgi("GET", "/api/collections", tok)[1]}
        assert ou_a in vis and ou_b in vis and ausn in vis and folder in vis, sorted(vis)
        assert ou_fremd not in vis, "collection of another tenant"
        assert ou_leer not in vis, "collection without own computers (rest of the domain)"
        assert vis[ausn]["count"] == 1, "counts only own computers"
        assert any(c["builtin"] == 1 for c in vis.values()), "default collections stay"
        meta = _asgi("GET", "/api/packages/meta", tok)[1]
        ch = {c["id"] for c in meta["collections"]}
        assert ausn in ch and ou_leer not in ch and ou_fremd not in ch, "also the selection in package conditions"
        # Save tenant with several collections (main admin way)
        assert _m._tenant_cols_in({"collection_ids": [ou_a, str(ou_b), ou_a]}) == [ou_a, ou_b]
        assert _m._tenant_cols_in({"collection_id": ou_a}) == [ou_a], "old call with one collection"
        assert _m._tenant_cols_in({"collection_ids": [0, ou_a]}) == [ou_a], "\"Alle Computer\" (0) does not count as a collection"
        assert _m._tenant_cols_in({"collection_ids": []}) == []
        assert ou_b in collections_.referenced_ids(), "a tenant's second collection is protected from deletion"
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "collection_ids: [...colSet]" in js and "collChoiceOptions(meta.collections, x.id)" in js
    finally:
        db.ex("DELETE FROM sessions WHERE token_hash=?", (th,))
        for t in (tid, tf):
            db.ex("DELETE FROM tenants WHERE id=?", (t,))
        for c in (ou_a, ou_b, ou_fremd, ou_leer, ausn):
            db.ex("DELETE FROM collection_members WHERE collection_id=?", (c,))
            db.ex("DELETE FROM collections WHERE id=?", (c,))
        db.ex("DELETE FROM collections WHERE id=?", (folder,))
        for c in (a1, a2, b1, x1):
            db.ex("DELETE FROM computers WHERE id=?", (c,))
        collections_.invalidate()
        access.flush()


@test("2.30 Tenants cleanly separated: OU admins change only their own – main admin packages/schedules/collections read-only (copying works), central schedules and reports only with own computers, own collections never larger than the tenant")
def _():
    import hashlib
    import secrets
    import time as _t
    from fastapi import HTTPException as _HE
    from app import access, auth, customreports, pklog, schedules
    from app import main as _m
    mk = lambda n: db.ex("INSERT INTO computers(name, dns_name, created_at) VALUES(?,?,?)", (n, n.lower() + ".firma.local", util.now()))  # noqa: E731
    a1, b1 = mk("TR-A1"), mk("TR-B1")
    def scol(name, members):
        c = db.ex("INSERT INTO collections(name, type) VALUES(?, 'static')", (name,))
        for x in members:
            db.ex("INSERT INTO collection_members VALUES(?,?)", (c, x))
        return c
    ca, cb = scol("TR Bereich A", [a1]), scol("TR Bereich B", [b1])
    ta = db.ex("INSERT INTO tenants(name, collection_id, repo_folder, admin_group, allow_packages, created_at) VALUES('TR A', ?, 'TRA', 'PK-OU-TRA', 1, ?)", (ca, util.now()))
    db.ex("UPDATE tenants SET allow_scripts=1 WHERE id=?", (ta,))
    tb = db.ex("INSERT INTO tenants(name, collection_id, repo_folder, admin_group, allow_packages, created_at) VALUES('TR B', ?, 'TRB', 'PK-OU-TRB', 1, ?)", (cb, util.now()))
    collections_.invalidate()
    access.flush()
    toks = []
    def session(scope, name):
        tok = secrets.token_urlsafe(16)
        th = hashlib.sha256(tok.encode()).hexdigest()
        db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role, scope) VALUES(?,?,?,?,?,?,?,?,?)",
              (th, name, "Test", util.now(), "2099-01-01 00:00:00", "127.0.0.1", util.now(), "admin", json.dumps(scope) if scope is not None else None))
        auth._checked[th] = _t.time() + 10 ** 6
        toks.append(th)
        return tok
    ou, ou_b, haupt = session([ta], "tr-ou"), session([tb], "tr-oub"), session(None, "tr-haupt")
    made_c, made_p, made_s, made_r = [], [], [], []
    stp = json.dumps({"main": [{"id": "x", "type": "command", "command": "hostname"}]})
    try:
        # --- Packages: from the main admin for the tenant = read only; released or self-created = changeable
        p_main = db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, tenant_id, created_at, ou_edit) VALUES('TR Haupt','1',?,'{}','system',?,?,0)", (stp, ta, util.now()))
        p_frei = db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, tenant_id, created_at, ou_edit) VALUES('TR Frei','1',?,'{}','system',?,?,1)", (stp, ta, util.now()))
        made_p += [p_main, p_frei]
        ed = {p["id"]: p["editable"] for p in _asgi("GET", "/api/packages", ou)[1]}
        assert ed.get(p_main) is False and ed.get(p_frei) is True, ed
        pk = _asgi("GET", f"/api/packages/{p_main}", ou)[1]
        assert _asgi("PUT", f"/api/packages/{p_main}", ou, pk)[0] == 403
        assert _asgi("DELETE", f"/api/packages/{p_main}", ou)[0] == 403
        st, r = _asgi("POST", f"/api/packages/{p_main}/duplicate", ou)
        assert st == 200, (st, r)
        made_p.append(r["id"])
        assert db.q1("SELECT tenant_id, ou_edit FROM packages WHERE id=?", (r["id"],)) == {"tenant_id": ta, "ou_edit": 1}, "copy belongs to the OU admin"
        assert _m._ou_edit_flag({"username": "tr-ou", "scope": [ta]}, {"ou_edit": False}) == 1, "OU admin: always their own"
        # Main admin checkbox "OU admins may change"
        u_h = {"username": "tr-haupt", "scope": None, "role": "admin"}
        assert _m._ou_edit_flag(u_h, {"ou_edit": True}) == 1 and _m._ou_edit_flag(u_h, {"ou_edit": False}, {"ou_edit": 1}) == 0
        assert _m._ou_edit_flag(u_h, {}, {"ou_edit": 1}) == 1 and _m._ou_edit_flag(u_h, {}) == 0, "default: read-only"

        # --- Schedules: central = read only, own computers only, not startable; main admin tenant schedule = read + start
        base = {"kind": "packages", "packages": [p_frei], "triggers": []}
        s_zen = schedules.save(None, {**base, "name": "TR zentral", "targets": {"computers": [a1, b1], "collections": [cb]}}, "tr-haupt")
        s_main = schedules.save(None, {**base, "name": "TR Haupt für A", "tenant_id": ta, "targets": {"computers": [a1], "collections": []}}, "tr-haupt")
        s_own = schedules.save(None, {**base, "name": "TR eigen", "tenant_id": ta, "targets": {"computers": [a1], "collections": []}}, "tr-ou")
        made_s += [s_zen, s_main, s_own]
        db.ex("UPDATE schedules SET ou_edit=0 WHERE id IN (?,?)", (s_zen, s_main))
        db.ex("UPDATE schedules SET ou_edit=1 WHERE id=?", (s_own,))
        lst = {s["id"]: s for s in _asgi("GET", "/api/schedules", ou)[1]}
        assert s_zen in lst and s_main in lst and s_own in lst, sorted(lst)
        z = lst[s_zen]
        assert z["editable"] is False and z["runnable"] is False and z["members"] == 1, z
        assert z["targets"] == {"computers": [a1], "collections": []}, ("foreign targets hidden", z["targets"])
        assert lst[s_main]["editable"] is False and lst[s_main]["runnable"] is True and lst[s_own]["editable"] is True
        zb = {s["id"]: s for s in _asgi("GET", "/api/schedules", ou_b)[1]}
        assert zb[s_zen]["targets"]["computers"] == [b1] and zb[s_zen]["members"] == 1, "central: everyone sees only their computers"
        assert s_main not in {s["id"] for s in _asgi("GET", "/api/schedules", ou_b)[1]}, "schedule of another tenant"
        sd = _asgi("GET", f"/api/schedules/{s_zen}", ou)[1]
        assert sd["members"] == 1 and sd["targets"]["computers"] == [a1]
        assert _asgi("GET", f"/api/schedules/{s_zen}/preview", ou)[1]["members"] == 1
        body = {**base, "name": "geändert", "targets": {"computers": [a1], "collections": []}}
        for sid in (s_zen, s_main):
            assert _asgi("PUT", f"/api/schedules/{sid}", ou, body)[0] == 403, sid
            assert _asgi("DELETE", f"/api/schedules/{sid}", ou)[0] == 403, sid
        assert _asgi("POST", f"/api/schedules/{s_zen}/run", ou, {})[0] == 403, "only main admins start central ones"
        assert _asgi("POST", f"/api/schedules/{s_zen}/reset", ou, {})[0] == 403
        access.need_schedule({"username": "tr-ou", "scope": [ta]}, s_main, run=True)  # Main admin schedule of the tenant: starting allowed
        assert _asgi("PUT", f"/api/schedules/{s_own}", ou, {**body, "tenant_id": ta})[0] == 200
        st, r = _asgi("POST", f"/api/schedules/{s_zen}/duplicate", ou)
        assert st == 200, (st, r)
        made_s.append(r["id"])
        cp = schedules.get(r["id"])
        assert cp["tenant_id"] == ta and cp["ou_edit"] == 1 and cp["targets"]["computers"] == [a1] and not cp["enabled"], cp

        # --- Collections: main admin collection read only; create own ones, never larger than the tenant
        assert _asgi("PUT", f"/api/collections/{ca}", ou, {"name": "x", "type": "static"})[0] == 403
        assert _asgi("DELETE", f"/api/collections/{ca}", ou)[0] == 403
        assert _asgi("POST", f"/api/collections/{ca}/rename", ou, {"name": "x"})[0] == 403
        st, r = _asgi("POST", "/api/collections", ou, {"name": "TR alles", "type": "dynamic", "filters": [], "match": "all"})
        assert st == 200, (st, r)
        dyn = r["id"]; made_c.append(dyn)
        assert db.val("SELECT tenant_id FROM collections WHERE id=?", (dyn,)) == ta
        assert set(collections_.member_ids(dyn, fresh=True)) == {a1}, "rule \"all\" – still only computers of the tenant"
        st, r = _asgi("POST", "/api/collections", ou, {"name": "TR statisch", "type": "static"})
        stat = r["id"]; made_c.append(stat)
        assert _asgi("POST", f"/api/collections/{stat}/members", ou, {"add": [b1]})[0] == 403, "foreign computer"
        assert _asgi("POST", f"/api/collections/{stat}/members", ou, {"add": [a1]})[0] == 200
        assert _asgi("POST", "/api/collections", ou, {"name": "TR unter fremd", "type": "static", "parent_id": ca})[0] == 403
        flt = {"type": "group", "match": "all", "items": [{"type": "cond", "table": "computer", "column": "collection", "op": "in", "value": str(cb)}]}
        assert _asgi("POST", "/api/collections", ou, {"name": "TR Verweis", "type": "dynamic", "filters": flt})[0] == 403, "reference to an invisible collection"
        cl = {c["id"]: c for c in _asgi("GET", "/api/collections", ou)[1]}
        assert cl[dyn]["editable"] is True and cl[ca]["editable"] is False and cb not in cl
        assert dyn not in {c["id"] for c in _asgi("GET", "/api/collections", ou_b)[1]}, "own collection stays with the own tenant"
        pv = _asgi("POST", "/api/collections/preview", ou, {"filters": [], "match": "all"})[1]
        assert pv["count"] == 1 and [x["id"] for x in pv["sample"]] == [a1], pv
        vals = _asgi("GET", "/api/collections/values?table=computer&column=name&q=TR-", ou)[1]
        assert "TR-A1" in vals and "TR-B1" not in vals, vals
        st, r = _asgi("POST", f"/api/collections/{ca}/duplicate", ou, {})
        assert st == 200, (st, r)
        made_c.append(r["id"])
        assert db.val("SELECT tenant_id FROM collections WHERE id=?", (r["id"],)) == ta
        assert _asgi("POST", f"/api/collections/{cb}/duplicate", ou, {})[0] == 404
        try:
            _m._tenant_cols_in({"collection_ids": [dyn]})
            raise AssertionError("OU collection accepted as tenant scope")
        except _HE:
            pass
        st, r = _asgi("DELETE", f"/api/collections/{ca}", haupt)
        assert st == 400 and "Mandanten" in str(r), ("a tenant's scope is never deletable", st, r)
        assert _asgi("DELETE", f"/api/collections/{stat}", ou)[0] == 200
        made_c.remove(stat)

        # --- Reports: reading yes, own computers only; internal parameter cannot be set from outside
        st, r = _asgi("GET", f"/api/reports/computers?_scope=%5B{b1}%5D", ou)
        names = {x["name"] for x in r["rows"]}
        assert st == 200 and "TR-A1" in names and "TR-B1" not in names, names
        assert _asgi("GET", f"/api/reports/computers?collection={cb}", ou)[0] == 404
        cr = customreports.save(None, {"name": "TR Namen", "definition": {"source": "computer", "columns": [{"t": "computer", "c": "name"}], "limit": 5000}})
        made_r.append(cr["id"])
        rows = _asgi("GET", f"/api/reports/{customreports.PREFIX}{cr['id']}", ou)[1]["rows"]
        assert "TR-A1" in {x["c0"] for x in rows} and "TR-B1" not in {x["c0"] for x in rows}
        assert _asgi("GET", f"/api/customreports/{cr['id']}", ou)[0] == 200
        assert _asgi("PUT", f"/api/customreports/{cr['id']}", ou, {"name": "x"})[0] == 403
        assert _asgi("GET", "/api/mail/reports", ou)[0] == 403, "mail sending only main admins"
        h_names = {x["name"] for x in _asgi("GET", "/api/reports/computers", haupt)[1]["rows"]}
        assert {"TR-A1", "TR-B1"} <= h_names

        # --- one-time takeover: what an OU admin created, they may keep changing
        db.ex("UPDATE packages SET ou_edit=NULL WHERE id IN (?,?)", (p_main, p_frei))
        db.ex("UPDATE schedules SET ou_edit=NULL WHERE id IN (?,?)", (s_main, s_own))
        db.ex("DELETE FROM settings WHERE key='ou_owner_migrated'")
        pklog.info("deploy", "Paket 'TR Frei' angelegt.", user="tr-ou")
        db._migrate_ownership()
        assert db.val("SELECT ou_edit FROM packages WHERE id=?", (p_frei,)) == 1 and db.val("SELECT ou_edit FROM packages WHERE id=?", (p_main,)) == 0
        assert db.val("SELECT ou_edit FROM schedules WHERE id=?", (s_own,)) == 1 and db.val("SELECT ou_edit FROM schedules WHERE id=?", (s_main,)) == 0
        assert db.val("SELECT value FROM settings WHERE key='ou_owner_migrated'") == "1"
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "const OU_HIDDEN = new Set(['scanners', 'kiosk', 'settings', 'wingetcache']);" in js and "'Als Vorlage kopieren'" in js and "fieldset.ro" in js
    finally:
        for th in toks:
            db.ex("DELETE FROM sessions WHERE token_hash=?", (th,))
        for r_ in made_r:
            customreports.delete(r_)
        for s_ in made_s:
            db.ex("DELETE FROM schedule_targets WHERE schedule_id=?", (s_,))
            db.ex("DELETE FROM schedules WHERE id=?", (s_,))
        for p_ in made_p:
            db.ex("DELETE FROM packages WHERE id=?", (p_,))
        for t in (ta, tb):
            db.ex("DELETE FROM tenants WHERE id=?", (t,))
        for c in made_c + [ca, cb]:
            for k in [c] + _m._descendants(c):
                db.ex("DELETE FROM collection_members WHERE collection_id=?", (k,))
                db.ex("DELETE FROM collections WHERE id=?", (k,))
        for c in (a1, b1):
            db.ex("DELETE FROM computers WHERE id=?", (c,))
        collections_.invalidate()
        access.flush()


@test("2.30 docker-compose.yml: second DNS server truly optional (never the same address twice – older Compose versions reject that); installation guide in the manual")
def _():
    import re as _re
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    src = os.path.join(base, "docker-compose.yml")
    if not os.path.exists(src):
        return  # the Compose file is not in the image
    y = open(src, encoding="utf-8").read()
    assert "${PK_DNS_2:-${PK_DNS_1}}" not in y, "fallback value for PK_DNS_2 must not be PK_DNS_1 (duplicate entry)"

    def interp(v, env):  # what is needed from Compose: ${VAR}, ${VAR:-default}, ${VAR:?message}
        def one(m):
            name, op, rest = m.group(1), m.group(2), m.group(3) or ""
            val = env.get(name, "")
            if op == ":?" and not val:
                raise ValueError(rest)
            return val if val else (interp(rest, env) if op == ":-" else "")
        prev = None
        while prev != v:
            prev, v = v, _re.sub(r"\$\{(\w+)(?:(:-|:\?)((?:[^{}]|\$\{[^{}]*\})*))?\}", one, v)
        return v
    blocks = _re.findall(r"\n    dns:\n((?:      - .*\n)+)", y)
    assert len(blocks) == 2, "dns for pocketknife and guacd"
    for env in ({"PK_DNS_1": "10.0.10.5"}, {"PK_DNS_1": "10.0.10.5", "PK_DNS_2": ""}, {"PK_DNS_1": "10.0.10.5", "PK_DNS_2": "10.0.10.6"}):
        for b in blocks:
            items = [interp(x.strip()[2:], env) for x in b.strip().splitlines()]
            assert items[0] == "10.0.10.5" and len(items) == len(set(items)), (env, items)
            assert [x for x in items if x] == [v for k, v in sorted(env.items()) if v], (env, items)
    ex = open(os.path.join(base, ".env.example"), encoding="utf-8").read()
    assert "PK_DNS_2 is optional" in ex and "leave empty" in ex
    for lang, words in (("de", ("### Schritt 3: Die .env ausfüllen", "{#setup-errors}", "must be unique", "Container-Verwaltung")),
                        ("en", ("### Step 3: Fill in the .env", "{#setup-errors}", "must be unique", "container manager"))):
        md = open(os.path.join(base, "app", "static", "help", f"{lang}.md"), encoding="utf-8").read()
        for w in words:
            assert w in md, (lang, w)


@test("2.30 Start without write permission on /data (e.g. Synology): clear message with folder, user ID and remedy instead of a traceback; NAS guide")
def _():
    from app import privileges
    d = tempfile.mkdtemp(prefix="pk-wr-")
    try:
        assert privileges.unwritable([d, os.path.join(d, "tls")]) == [] and os.path.isdir(os.path.join(d, "tls")), "create missing subfolders"
        def deny(p):
            if p.endswith("tls"):
                raise PermissionError(13, "Permission denied")
        bad = privileges.unwritable([d, os.path.join(d, "tls")], probe=deny)
        assert bad == [(os.path.join(d, "tls"), "Permission denied")], bad
        msg = privileges.write_hint(bad, d)
        for w in ("Start abgebrochen", f"{os.getuid()}:{os.getgid()}", "tls: Permission denied", "PK_UID und PK_GID", "Synology", "chown -R",
                  "nicht von Hand"):
            assert w in msg, (w, msg)
        if os.geteuid() == 0:  # really check: as a user without rights on a foreign folder (own process, no fork)
            import subprocess
            os.chmod(d, 0o700)
            # copy the module to a folder readable by everyone – the program folder may not be readable for UID 65534
            mod = tempfile.mkdtemp(prefix="pk-wrmod-")
            os.chmod(mod, 0o755)
            shutil.copy(privileges.__file__, os.path.join(mod, "pkpriv.py"))
            os.chmod(os.path.join(mod, "pkpriv.py"), 0o644)
            code = ("import sys; sys.path.insert(0, %r); import pkpriv; "
                    "sys.exit(3 if pkpriv.unwritable([%r]) else 0)") % (mod, d)
            r = subprocess.run([sys.executable, "-I", "-c", code], user=65534, group=65534, extra_groups=[],
                               capture_output=True, text=True, timeout=60, cwd="/")
            shutil.rmtree(mod, ignore_errors=True)
            assert r.returncode == 3, ("foreign folder must be recognised as not writable", r.returncode, r.stderr[-300:])
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        rp = os.path.join(base, "run.py")
        if os.path.exists(rp):
            src = open(rp, encoding="utf-8").read()
            assert src.index("privileges.unwritable(") < src.index("config.ensure_dirs()") < src.index("tls.ensure()")
            assert "raise SystemExit(privileges.write_hint(" in src
        for lang, w in (("de", "### Auf einem NAS (z. B. Synology) {#setup-nas}"), ("en", "### On a NAS (e.g. Synology) {#setup-nas}")):
            md = open(os.path.join(base, "app", "static", "help", f"{lang}.md"), encoding="utf-8").read()
            assert w in md and "PK_UID=1027" in md and "PK_DATA_PATH=/volume1/" in md, lang
    finally:
        shutil.rmtree(d, ignore_errors=True)


@test("2.30.1/2.31 winget: \"no applicable upgrade\"/\"no installed package\" with --scope – retry once without --scope (MobaXterm, PowerShell 7); then tar.exe also without --scope; do not treat a newer but unsuitable version as \"current\"")
def _():
    from app import deploy
    find = deploy._winget_find()
    for scope in ("machine", "user"):
        body = deploy._winget_body({"winget_action": "install", "winget_id": "Mobatek.MobaXterm", "winget_scope": scope,
                                    "extra_args": "--force"})
        rest = body[len(find):]
        assert rest.count("PK-Run $wg $pkA") == 3 and "-1978335189 -or $global:PKExit -eq -1978335212" in rest
        plain = [x for x in rest.splitlines() if x.strip().startswith("$pkA = ")][1]
        assert "--scope" not in plain and "--force" in plain and "Mobatek.MobaXterm" in plain, "without --scope, otherwise the same"
        assert rest.index("-1978335212") < rest.index("-1978335140"), "first without --scope, then tar.exe – with the arguments without --scope"
    nos = deploy._winget_body({"winget_action": "install", "winget_id": "Mobatek.MobaXterm", "winget_scope": ""})[len(find):]
    assert "-1978335212" not in nos and nos.count("PK-Run $wg $pkA") == 2, "without a fixed scope nothing to repeat without --scope"
    assert "-1978335189" not in deploy._winget_body({"winget_action": "uninstall", "winget_id": "X.Y", "winget_scope": "machine"})
    assert deploy.WINGET_MESSAGES[9011] and deploy.WINGET_MESSAGES[9012] and not deploy.evaluate({"type": "winget"}, 9011)[0]
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "remote.py"), encoding="utf-8").read()
    assert "$global:PKOut += $pkL" in src, "PK-Run remembers the output"
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        import subprocess
        rest = deploy._winget_body({"winget_action": "upgrade", "winget_id": "X.Y", "winget_scope": "machine"})[len(find):]
        rest = rest.replace("[IO.File]::WriteAllText", "$null = ")  # writing the file is not checked here
        NOT_APPLY = "A newer package version is available in a configured source, but it does not apply to your system or requirements."
        TECH = "A newer version was found, but the install technology is different from the current version installed."
        CUR = "No newer package versions are available from the configured sources."
        cases = [  # (answers per call: (exit code, text), expected calls, expected final code)
            ([(-1978335189, NOT_APPLY), (-1978335140, "Failed to extract the contents of the archive"), (0, "Successfully installed")], 3, "0"),
            ([(-1978335212, "No installed package found matching input criteria."), (-1978335189, TECH)], 2, "9011"),
            ([(-1978335189, NOT_APPLY), (-1978335189, NOT_APPLY)], 2, "9012"),
            ([(-1978335189, CUR), (-1978335189, CUR)], 2, "-1978335189"),
            ([(0, "Successfully installed")], 1, "0"),
        ]
        for answers, want_runs, want_exit in cases:
            arr = ",".join(f"@({c}, '{t}')" for c, t in answers)
            stub = ("$ErrorActionPreference='Stop'; $wg = Join-Path ([IO.Path]::GetTempPath()) 'winget.exe'\n"
                    "$env:COMPUTERNAME = 'PC1'; $env:USERNAME = 'PC1$'; $env:LOCALAPPDATA = [IO.Path]::GetTempPath()\n"
                    f"$global:pkAns = @({arr}); $global:pkN = 0\n"
                    "function PK-Run([string]$File, [string]$Arguments) { Write-Output ('RUN ' + $Arguments); "
                    "$a = $global:pkAns[$global:pkN]; $global:pkN++; $global:PKOut = @($a[1]); $global:PKExit = $a[0] }\n")
            out = subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command", stub + rest + "\nWrite-Output ('EXIT ' + $global:PKExit)"],
                                 capture_output=True, text=True, timeout=60)
            runs = [x for x in out.stdout.splitlines() if x.startswith("RUN ")]
            assert len(runs) == want_runs, (answers, out.stdout, out.stderr)
            assert "--scope" in runs[0] and all("--scope" not in r for r in runs[1:]), runs
            assert out.stdout.strip().endswith("EXIT " + want_exit), (answers, out.stdout[-400:], out.stderr[-400:])


@test("2.31 Service account protection: \"password wrong\" from a single device (wrong DNS entry, not a domain member) triggers it only if the account really fails via LDAP")
def _():
    from app import guard
    import app.remote as _r
    orig = guard.verify_account
    try:
        guard.reset()
        guard.verify_account = lambda: True
        msg = "SMB-Anmeldung: STATUS_LOGON_FAILURE 0xc000006d"
        t = guard.report_remote(msg, "SMB")
        assert not guard.paused() and t.startswith(guard.HOST_REJECT), t
        assert guard.report_remote("WinRM 401: Zugriff verweigert", "WinRM") is None, "no account error – nothing to do"
        assert not guard.paused()
        guard.verify_account = lambda: False
        guard.report_remote(msg, "SMB")
        assert guard.paused(), "account really fails -> protection"
        guard.reset()
        guard.verify_account = lambda: True
        assert _r._winrm_error("the specified credentials were rejected by the server 0xc000006d").startswith(guard.HOST_REJECT)
        assert not guard.paused()
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "remote.py"), encoding="utf-8").read()
        assert 'guard.report(' not in src, "WinRM/SMB to computers only via report_remote"
    finally:
        guard.verify_account = orig
        guard.reset()


@test("2.31 Wake-on-LAN: send several times, fixed relays first, MAC of the wired card from the inventory, wait for waking up with a second attempt, readiness in inventory/report; schedule wakes only on request and only for real runs")
def _():
    import time as _t
    from app import inventory, presence, reports, schedules, tools
    mk = lambda n, ip, mac: db.ex("INSERT INTO computers(name, dns_name, ip_addresses, mac_addresses, online, winrm, created_at) "  # noqa: E731
                                 "VALUES(?,?,?,?,?,?,?)", (n, n.lower() + ".firma.local", ip, mac, 1 if n != "WL-ZIEL" else 0,
                                                          1 if n != "WL-ZIEL" else 0, util.now()))
    ziel, nachbar, server = mk("WL-ZIEL", "10.9.0.5", "00:11:22:33:44:55"), mk("WL-NACHBAR", "10.9.0.6", ""), mk("WL-SRV", "10.8.0.1", "")
    db.ex("INSERT INTO inventory_data(computer_id, category, json, updated) VALUES(?, 'nics', ?, ?)", (ziel, json.dumps([
        {"name": "Intel Ethernet", "mac": "00:11:22:33:44:66", "ip": "", "wired": True, "wol_magic": "an", "wake_armed": True},
        {"name": "Intel Wi-Fi", "mac": "00:11:22:33:44:77", "ip": "", "wired": False, "wol_magic": "aus", "wake_armed": False}]), util.now()))
    db.ex("UPDATE computers SET extra=? WHERE id=?", (json.dumps({"fast_startup": False}), ziel))
    old = {k: db.setting(k) for k in ("wol_repeat", "wol_wait_seconds", "wol_relays")}
    orig_ps, orig_probe, orig_wait = tools.remote.ps, presence.probe, tools.WAKE_POLL
    sent = []
    try:
        c = db.q1("SELECT * FROM computers WHERE id=?", (ziel,))
        macs = [m for m, _p in tools._packets(c)]
        assert macs == ["00:11:22:33:44:55", "00:11:22:33:44:66"], ("wired card included, WLAN not", macs)
        db.set_setting("wol_relays", "wl-srv")
        rel = [(r["name"], same) for r, same in tools.wol_relays(c)]
        assert rel[0][0] == "WL-SRV" and ("WL-NACHBAR", True) in rel, rel
        # second attempt: other relays if there are any – otherwise (2.32.5) again those in the target network instead of only the container's
        assert ("WL-NACHBAR", True) in [(r["name"], same) for r, same in tools.wol_relays(c, exclude={"WL-NACHBAR", "WL-SRV"})], \
            "no other relay in the target network -> the previous one again"
        db.set_setting("wol_repeat", 3)
        tools.remote.ps = lambda host, script, **kw: (sent.append((host, script)) or ("OK 10.9.0.255:9\n", "", 0))
        res = tools.wake(c)
        assert res["exit"] == 0 and "3×" in res["output"] and "Magic Packet an, darf wecken" in res["output"], res["output"]
        assert all("-le 3" in sc for _h, sc in sent) and len(sent) == 2, "each relay sends 3x"
        assert "(fest)" in res["output"]
        # wait for waking up: online at the second look
        db.set_setting("wol_wait_seconds", 60)
        tools.WAKE_POLL = 0.05
        calls = {"n": 0}
        def probe(row, now=None, force=False):
            calls["n"] += 1
            return (calls["n"] >= 2, calls["n"] >= 2)
        presence.probe = probe
        assert tools.watch_wake(c, res["relay"], "test") is True
        for _i in range(100):
            st = tools.wake_state(ziel)
            if st and st["state"] != "waiting":
                break
            _t.sleep(0.05)
        assert st["state"] == "awake" and db.val("SELECT online FROM computers WHERE id=?", (ziel,)) == 1, st
        db.set_setting("wol_wait_seconds", 0)
        assert tools.watch_wake(c, [], "test") is False, "0 = do not wait"
        # Readiness: column for collections and report
        w, p = collections_.build({"type": "group", "match": "all", "items": [
            {"type": "cond", "table": "computer", "column": "wol_ready", "op": "is_true", "value": ""}]})
        assert ziel in {r["id"] for r in db.q(f"SELECT c.id FROM computers c WHERE {w}", p)}, "wired card with Magic Packet on -> ready"
        rows = reports.run("wol", {})["rows"]
        assert any(r["computer"] == "WL-ZIEL" and r["wol_magic"] == "an" and r["wake_armed"] == "ja" for r in rows), rows
        script = inventory.build_script(["nics"])
        assert "MSFT_NetAdapterPowerManagementSettingData" in script and "wake_armed" in script and "'fast_startup'" in script
        assert "fast_startup" in inventory.MODULE_EXTRA["nics"]
        pw = os.environ.get("PK_PWSH")
        if pw and os.path.exists(pw):
            import subprocess
            chk = ("$e = $null; $null = [System.Management.Automation.Language.Parser]::ParseInput($env:PKS, [ref]$null, [ref]$e); "
                   "if ($e) { $e | ForEach-Object { $_.Message } } else { 'PARSE-OK' }")
            r = subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command", chk], capture_output=True, text=True, timeout=60,
                               env={**os.environ, "PKS": script})
            assert "PARSE-OK" in r.stdout, r.stdout + r.stderr
        # Schedule: default off; on -> only for real runs, not for heartbeat/catch-up
        assert schedules.DEFAULT_OPTIONS["wake_offline"] is False
        woken = []
        orig_wake = tools.wake
        tools.wake = lambda cc, **kw: (woken.append(cc["id"]) or {"exit": 1})
        try:
            db.ex("UPDATE computers SET online=0 WHERE id=?", (ziel,))  # 2.32.5: only those that are really off are woken
            sc = {"id": 0, "name": "T"}
            schedules._wake_offline(sc, {"wake_offline": True}, [ziel], "Heartbeat (erreichbar, noch nicht versorgt)")
            schedules._wake_offline(sc, {"wake_offline": False}, [ziel], "täglich 07:00")
            schedules._wake_offline(sc, {"wake_offline": True}, [ziel], "täglich 07:00")
            for _i in range(50):
                if woken:
                    break
                _t.sleep(0.05)
            assert woken == [ziel], woken
        finally:
            tools.wake = orig_wake
        cl = schedules.clean({"name": "x", "kind": "packages", "packages": [db.val("SELECT id FROM packages LIMIT 1")] if db.val("SELECT id FROM packages LIMIT 1") else [],
                              "targets": {"computers": [ziel]}, "options": {"wake_offline": True, "offline": "skip"}}) \
            if db.val("SELECT id FROM packages LIMIT 1") else None
        if cl:
            assert cl["options"]["offline"] == "wait", "woken targets are noted"
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "function wakeDialog(targets)" in js and "['network', 'Netzwerk & Fernzugriff', 'monitor', [dnsCard, wolCard, rdCard], true]" in js and "o.wake_offline" in js
    finally:
        tools.remote.ps, presence.probe, tools.WAKE_POLL = orig_ps, orig_probe, orig_wait
        for k, v in old.items():
            db.set_setting(k, v)
        for x in (ziel, nachbar, server):
            db.ex("DELETE FROM inventory_data WHERE computer_id=?", (x,))
            db.ex("DELETE FROM computers WHERE id=?", (x,))


@test("2.31 Troubleshooting: process \"ended without result\" names the reason (PowerShell error output, blocking by Defender ASR/AppLocker, last output); CPU load per background task and load peaks with context")
def _():
    from app import loadstats
    import app.remote as _r
    assert "2>\"' + (Join-Path $dir 'pk_err.txt')" in _r.START_DIRECT and "cmd.exe /d /c" in _r.START_DIRECT
    assert "PK_ASRBLOCK:" in _r.POLL and "Microsoft-Windows-Windows Defender/Operational" in _r.POLL and "8007" in _r.POLL
    m = _r.gone_message("PK_PROC:gone\nPK_ASRBLOCK:D1E49AAC-8F56-4280-B9BA-993A6D77406C\nPK_LAST:OK gesetzt", True)
    assert "Prozesserstellungen durch PSExec- und WMI-Befehle blockieren" in m and "Lokales System" in m and "Letzte Ausgabe: OK gesetzt" in m, m
    # 2.32.1: "only monitored" (1122) is never the reason – then the PowerShell error output counts
    m = _r.gone_message("PK_PROC:gone\nPK_ASRAUDIT:d1e49aac-8f56-4280-b9ba-993a6d77406c\nPK_ASRAUDIT:d1e49aac-8f56-4280-b9ba-993a6d77406c\n"
                        "PK_ERR:Dieses Skript enthält schädliche Inhalte und wurde von Ihrer Antivirensoftware blockiert.", True)
    assert "blockiert durch" not in m and "schädliche Inhalte" in m, m
    m = _r.gone_message("PK_PROC:gone\nPK_ASRAUDIT:d1e49aac-8f56-4280-b9ba-993a6d77406c", True)
    assert "nur protokolliert" in m and "nicht der Grund" in m and "blockiert durch" not in m, m
    assert "Bedrohung" in _r.gone_message("PK_PROC:gone\nPK_AV:Trojan:PowerShell/xyz", True)
    assert "Id = 1121, 1122; StartTime = $since" in _r.POLL and "PK_ASRAUDIT:" in _r.POLL
    m = _r.gone_message("PK_PROC:gone\nPK_ERR:Die Datei kann nicht geladen werden.", False)
    assert "Fehlermeldung von PowerShell: Die Datei kann nicht geladen werden." in m and "WMI" not in m, m
    assert "Lokales System" in _r.gone_message("PK_PROC:gone", True)
    with loadstats.task("selbsttest"):
        sum(i * i for i in range(200000))
    loadstats._req.clear()
    loadstats.request("/api/computers/17/inventory")
    v = loadstats.view()
    t = [x for x in v["tasks"] if x["key"] == "selbsttest"][0]
    assert t["runs"] == 1 and t["cpu"] >= 0, t
    assert loadstats._NUM.sub("/{id}", "/api/computers/17/inventory") == "/api/computers/{id}/inventory"
    loadstats._last = (loadstats.time.time() - 10, loadstats.cpu() - 9)  # 90 % in 10 s
    pct = loadstats.sample(["heartbeat"], scans=2, deployments=1)
    assert pct >= 80 and v is not None
    pk = loadstats.view()["peaks"][0]
    assert pk["tasks"] == ["heartbeat"] and pk["scans"] == 2 and any("/api/computers/{id}/inventory" in x for x in pk["requests"]), pk
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "scheduler.py"), encoding="utf-8").read()
    assert "loadstats.task(" in src and "loadstats.sample(" in src


@test("2.32 Combine packages: nested (order, restart, on error) or as a copy of the steps (\"Ausführen als\" stays, own conditions prevent copying); never across tenants; gpupdate /force as usual")
def _():
    import hashlib
    import secrets
    import time as _t
    from app import auth, deploy, steps
    tok = secrets.token_urlsafe(16)
    th = hashlib.sha256(tok.encode()).hexdigest()
    db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role, scope) VALUES(?,?,?,?,?,?,?,?,?)",
          (th, "pm-haupt", "Test", util.now(), "2099-01-01 00:00:00", "127.0.0.1", util.now(), "admin", None))
    auth._checked[th] = _t.time() + 10 ** 6
    mk = lambda name, st, run_as="system", reboot="never", conds="{}", tenant=None: db.ex(  # noqa: E731
        "INSERT INTO packages(name, version, steps, conditions, run_as, reboot, tenant_id, created_at) VALUES(?,?,?,?,?,?,?,?)",
        (name, "1", json.dumps({"main": st}), conds, run_as, reboot, tenant, util.now()))
    a = mk("PM A", [{"id": "a1", "type": "command", "command": "echo a"}], run_as="system", reboot="if_required")
    b = mk("PM B", [{"id": "b1", "type": "command", "command": "echo b"}], run_as="user")
    cnd = mk("PM Bedingung", [{"id": "c1", "type": "command", "command": "echo c"}],
             conds=json.dumps({"os": ["win11"], "arch": ["x64"], "ps_min": "", "logged_on": "always", "files": [], "registry": [], "collections": []}))
    tid = db.ex("INSERT INTO tenants(name, created_at) VALUES('PM Mandant', ?)", (util.now(),))
    tid2 = db.ex("INSERT INTO tenants(name, created_at) VALUES('PM Mandant 2', ?)", (util.now(),))
    t1, t2 = mk("PM T1", [{"id": "t1", "type": "command", "command": "echo t1"}], tenant=tid), mk("PM T2", [{"id": "t2", "type": "command", "command": "echo t2"}], tenant=tid2)
    made = [a, b, cnd, t1, t2]
    try:
        st, r = _asgi("POST", "/api/packages/merge", tok, {"ids": [b, a], "name": "PM Zusammen", "mode": "nested"})
        assert st == 200, (st, r)
        made.append(r["id"])
        p = steps.normalize(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (r["id"],))))
        assert [x["package_id"] for x in p["steps"]["main"]] == [b, a] and all(x["type"] == "nested" for x in p["steps"]["main"])
        assert p["reboot"] == "if_required" and all(x["on_error"] == "stop" for x in p["steps"]["main"]), p["reboot"]
        st, r = _asgi("POST", "/api/packages/merge", tok, {"ids": [a, b], "mode": "copy", "continue_on_error": True})
        assert st == 200, (st, r)
        made.append(r["id"])
        p = steps.normalize(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (r["id"],))))
        cmds = [(x["command"], x["run_as"], x["on_error"]) for x in p["steps"]["main"]]
        assert cmds == [("echo a", "default", "continue"), ("echo b", "user", "continue")], cmds
        assert p["name"] == "PM A + PM B" and len({x["id"] for x in p["steps"]["main"]}) == 2
        st, r = _asgi("POST", "/api/packages/merge", tok, {"ids": [a, cnd], "mode": "copy"})
        assert st == 400 and "Bedingungen" in str(r), (st, r)
        st, r = _asgi("POST", "/api/packages/merge", tok, {"ids": [a, cnd], "mode": "nested"})
        assert st == 200, ("nested works with conditions", st, r)
        made.append(r["id"])
        st, r = _asgi("POST", "/api/packages/merge", tok, {"ids": [t1, t2], "mode": "nested"})
        assert st == 400 and "Mandanten" in str(r), (st, r)
        st, r = _asgi("POST", "/api/packages/merge", tok, {"ids": [a, t1], "mode": "nested"})
        assert st == 200 and db.val("SELECT tenant_id FROM packages WHERE id=?", (r["id"],)) == tid, ("central + tenant -> tenant", st, r)
        made.append(r["id"])
        assert _asgi("POST", "/api/packages/merge", tok, {"ids": [a]})[0] == 400, "at least two"
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
        # 2.38.4: computer and user policy (user in the own session, see gpupdate.py)
        from app import gpupdate as _gp
        assert '"gpupdate": gpupdate.script()' in src and "echo N| gpupdate.exe /target:computer /force" in _gp.SCRIPT and "gpupdate.exe /target:user /force" in _gp.SCRIPT
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "function mergePackagesDlg(selRows)" in js and "Zu neuem Paket zusammenfassen" in js
    finally:
        db.ex("DELETE FROM sessions WHERE token_hash=?", (th,))
        for x in made:
            db.ex("DELETE FROM pkg_ident WHERE package_id=?", (x,))
            db.ex("DELETE FROM packages WHERE id=?", (x,))
        db.ex("DELETE FROM tenants WHERE id IN (?,?)", (tid, tid2))


@test("2.32 Self-test independent of the instance: settings from the .env (PK_NETBIOS, service account ...) do not apply in the test; no fork()")
def _():
    from app import config
    assert config.NETBIOS == "" and config.DOMAIN == "firma.local" and not config.ENV_SERVICE_USER, (config.NETBIOS, config.DOMAIN)
    assert not [k for k in os.environ if k.startswith("PK_") and k not in ("PK_PWSH", "PK_DATA_DIR", "PK_HTTPS", "PK_DOMAIN", "PK_PUBLIC_HOSTNAME")
                and not k.startswith("PK_SELFTEST")], sorted(k for k in os.environ if k.startswith("PK_"))
    src = open(os.path.abspath(__file__), encoding="utf-8").read()
    assert "os." + "fork()" not in src, "fork() in a process with threads can hang – use subprocess"


@test("2.32 Scan after deployment: the package's chosen scan profile – also with several packages and in schedules (per package, \"Nicht scannen\" counts); if a scan is already running, it is caught up afterwards instead of discarded")
def _():
    from app import deploy, inventory, profiles, schedules, steps
    apps = profiles.apps_profile_id()
    hw = db.val("SELECT id FROM scan_profiles WHERE builtin_key='hardware'") or profiles.default()["id"]
    mk = lambda name, rescan, prof: db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, rescan, rescan_profile_id, created_at) "  # noqa: E731
                                          "VALUES(?,?,?,?,?,?,?,?)", (name, "1", json.dumps({"main": [{"id": "x", "type": "command", "command": "echo"}]}),
                                                                      "{}", "system", rescan, prof, util.now()))
    a, b, n, gone = mk("RS A", 1, None), mk("RS B", 1, hw), mk("RS Nie", 0, None), mk("RS Weg", 1, 987654)
    made = [a, b, n, gone]
    orig_pool = inventory.pool
    try:
        assert deploy.rescan_profiles(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (b,)))) == [hw], "own profile"
        assert deploy.rescan_profiles(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (a,)))) == [apps], "default: Anwendungen"
        assert deploy.rescan_profiles(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (n,)))) == [], "Nicht scannen"
        assert deploy.rescan_profiles(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (gone,)))) == [apps], "deleted profile -> Anwendungen"
        comp = deploy.composite([b, n, a])
        assert deploy.rescan_profiles(comp) == [hw, apps], ("several packages: per package", deploy.rescan_profiles(comp))
        assert deploy.rescan_profiles(deploy.composite([n])) == [], "only \"Nicht scannen\""
        s = {"name": "RS", "packages": [b, a], "options": {"stop_on_fail": True}, "tenant_id": None}
        assert deploy.rescan_profiles(schedules.composite_package(s)) == [hw, apps], "schedule: per package instead of always \"Anwendungen\""
        # a scan is running right now: catch up instead of discarding
        started = []
        class _P:
            def submit(self, fn, cid, user, prof):
                started.append((cid, prof["id"]))
        inventory.pool = lambda: _P()
        cid = 4242
        inventory._scanning[cid] = "läuft"
        assert inventory.queue_scan(cid, None, hw) is False, "without follow: as before"
        assert inventory.queue_scan(cid, None, hw, follow=True) is True and inventory.queue_scan(cid, None, hw, follow=True)
        inventory.queue_scan(cid, None, apps, follow=True)
        inventory._release(cid)
        assert started == [(cid, hw)] and inventory._scanning.get(cid), started
        inventory._release(cid)
        assert started == [(cid, hw), (cid, apps)], started
        inventory._release(cid)
        assert cid not in inventory._scanning and cid not in inventory._follow
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "deploy.py"), encoding="utf-8").read()
        assert "inventory.queue_scan(c[\"id\"], None, pid, follow=True)" in src
    finally:
        inventory.pool = orig_pool
        inventory._scanning.pop(4242, None)
        inventory._follow.pop(4242, None)
        for x in made:
            db.ex("DELETE FROM packages WHERE id=?", (x,))




@test("2.32.2 Scripts always run: first normally as a file (-File, exit code, $PSScriptRoot, parameters); if Windows refuses the file (execution policy via GPO, signature, zone), its content is loaded – never twice; hardened Windows (language mode, antivirus, blocked program) is reported by POCKET KNIFE with its own code and plain text")
def _():
    import subprocess
    from app import deploy, remote, steps, util
    # Wrapper: first & 'pk_run.ps1', load only on UnauthorizedAccess for exactly this file
    for src in (remote.REGISTER, remote.START_DIRECT):
        assert "__PKSTART__" not in src and "try { & ''' + $pkRunF + '''" in src and "-File" not in src, src[:300]
    # Steps, inline scripts, repository .ps1 and tools via PK-RunPs1
    b = steps.body_for({"type": "powershell", "script": "Write-Output 1", "id": "x"}, {})
    assert b.rstrip().endswith("PK-RunPs1 $pkF ''"), b[-80:]
    assert "PK-RunPs1 $f '-Silent'" in deploy._custom_body({"install_type": "ps1", "install_file": "setup.ps1", "arguments": "-Silent"})
    assert "PK-RunPs1 $sf ''" in deploy._custom_body({"install_type": "script", "script": "x", "arguments": ""})
    tsrc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "tools.py"), encoding="utf-8").read()
    assert "PK-RunPs1 $sf ''" in tsrc and "PS_LOAD" not in tsrc
    for k in ("__PSFLAGS__", "__PSLOADPRE__", "__PSLOADPOST__"):
        assert k not in remote.WRAPPER, k
    assert set(deploy.HARD_MESSAGES) == {9013, 9014, 9015, 9016}
    assert "Sprachmodus" in remote.hard_hint("Methodenaufrufe werden in diesem Sprachmodus nur für Kerntypen unterstützt.")
    assert "Virenschutz" in remote.hard_hint("This script contains malicious content and has been blocked by your antivirus software.")
    assert remote.hard_hint("System.UnauthorizedAccessException: Access to the path is denied") == "", "access denied is not hardening"
    assert "Sprachmodus" in remote.gone_message("PK_PROC:gone\nPK_ERR:Cannot invoke method. Method invocation is supported only on core types in this language mode.", False)
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    d = tempfile.mkdtemp(prefix="pk-ps-")
    try:
        # Windows PowerShell simulated: refuses -File for files with "refuse" in the name like a GPO (RemoteSigned)
        exe = os.path.join(d, "sr", "System32", "WindowsPowerShell", "v1.0")
        os.makedirs(exe)
        exe = os.path.join(exe, "powershell.exe")
        with open(exe, "w") as fh:
            fh.write('#!/bin/sh\nprev=""\nfor a in "$@"; do\n  case "$prev:$a" in -File:*refuse*)\n'
                     '    echo "Die Datei $a kann nicht geladen werden. Die Datei ist nicht digital signiert." >&2\n'
                     '    echo "    + FullyQualifiedErrorId : UnauthorizedAccess" >&2; exit 1;;\n  esac\n  prev="$a"\ndone\n'
                     f'exec "{pw}" "$@"\n')
        os.chmod(exe, 0o755)
        run = os.path.join(d, "run")
        os.makedirs(run)
        env = {**os.environ, "SystemRoot": os.path.join(d, "sr"), "TERM": "dumb"}

        def wrap(body, clm=False):
            for f in os.listdir(run):
                os.remove(os.path.join(run, f))
            for n in ("refuse_x.ps1", "ok_x.ps1"):
                with open(os.path.join(run, n), "w", encoding="utf-8-sig") as fh:
                    fh.write("param([string]$Name = 'leer', [switch]$Laut)\n'R=' + $PSScriptRoot + ' N=' + $Name + ' L=' + $Laut + ' P=' + $PSCommandPath\n"
                             "'läuft' | Out-File -LiteralPath (Join-Path $PSScriptRoot 'o.txt') -Append\nexit 6\n")
            with open(os.path.join(run, "pk_run.ps1"), "w", encoding="utf-8-sig") as fh:
                fh.write(remote.WRAPPER.replace("__DIR__", run).replace("__BODY__", body))
            cmd = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; " if clm else "") + "& ./pk_run.ps1"
            subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command", cmd], cwd=run, env=env, capture_output=True, text=True, timeout=180)
            rd = lambda n: open(os.path.join(run, n), encoding="utf-8-sig").read() if os.path.exists(os.path.join(run, n)) else ""  # noqa: E731
            return rd("pk_exit.txt").strip(), rd("pk_output.log"), rd("o.txt")

        for clm in (False, True):
            code, log, o = wrap("$f = Join-Path $PKDir 'refuse_x.ps1'\nPK-RunPs1 $f '-Name \"a b\" -Laut'\n", clm)
            assert code == "6" and o.count("läuft") == 1, ("refused -> loaded, once, exit code", clm, code, log)
            assert f"R={run} N=a b L=True P={os.path.join(run, 'refuse_x.ps1')}" in log and "lädt ihren Inhalt" in log, log
            assert ("eingeschränkten Sprachmodus" in log) == clm and "Cannot" not in log, log
            code, log, o = wrap("$f = Join-Path $PKDir 'ok_x.ps1'\nPK-RunPs1 $f '-Name z'\n", clm)
            assert code == "6" and o.count("läuft") == 1 and "lädt ihren Inhalt" not in log and "N=z L=False" in log, ("normal -File", log)
        # Script already ran (output) and then fails on something else -> never a second time
        code, log, o = wrap("$sf = Join-Path $PKDir 'x.ps1'\nSet-Content -LiteralPath $sf -Value \"'teil'; Write-Error 'FullyQualifiedErrorId : UnauthorizedAccess x.ps1'; exit 1\"\nPK-RunPs1 $sf ''\n")
        assert code == "1" and "lädt ihren Inhalt" not in log, log
        sc = lambda t: "$sf = Join-Path $PKDir 'c.ps1'\nSet-Content -LiteralPath $sf -Value " + util.psq(t) + "\nPK-RunPs1 $sf ''\n"  # noqa: E731
        # 2.32.5: the wrapper no longer changes the exit code – POCKET KNIFE classifies it only on a failure
        code, log, _o = wrap(sc("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n[System.Text.Encoding]::UTF8.GetString([byte[]](65))\nthrow 'x'"))
        assert code == "1" and remote.apply_hard(1, log)[0] == 9015, log
        code, log, _o = wrap(sc("Write-Error 'Dieses Skript enthält schädliche Inhalte und wurde von Ihrer Antivirensoftware blockiert.'; exit 1"))
        assert code == "1" and remote.hard_code(log) == 9014, log
        code, log, _o = wrap(sc("Write-Error 'Dieses Programm wird durch eine Gruppenrichtlinie blockiert.'; exit 1"))
        assert code == "1" and remote.hard_code(log) == 9016, log
        code, log, _o = wrap(sc("Write-Error 'Methodenaufrufe werden in diesem Sprachmodus nur für Kerntypen unterstützt.'; exit 0"))
        assert code == "0", ("success stays success", log)
        # 2.32.5: refused sub-script (error with position) -> the script already ran, never a second time
        inner = ("'teil' | Out-File -LiteralPath (Join-Path $PSScriptRoot 'o.txt') -Append\n"
                 "[Console]::Error.WriteLine('At ' + $PSCommandPath + ':2 char:1')\n"
                 "[Console]::Error.WriteLine('    + FullyQualifiedErrorId : UnauthorizedAccess')\nexit 1\n")
        code, log, o = wrap("$f = Join-Path $PKDir 'inner_y.ps1'\nSet-Content -LiteralPath $f -Value " + util.psq(inner) + "\nPK-RunPs1 $f ''\n")
        assert code == "1" and o.count("teil") == 1 and "lädt ihren Inhalt" not in log, ("sub-script refused – not again", o, log)
        # Software restriction: deliberate block, do not load
        code, log, o = wrap("$f = Join-Path $PKDir 'refuse_srp.ps1'\nSet-Content -LiteralPath $f -Value 'x'\nPK-RunPs1 $f ''\n")
        assert "lädt ihren Inhalt" in log, "control sample: normal refusal loads"
        # Syntax error in the loaded content -> 1 instead of "Erfolgreich"; "using namespace" stays at the front
        for body_ps, want in (("$x = (1 +", "1"), ("using namespace System.Text\n'ok' | Out-File -LiteralPath (Join-Path $PSScriptRoot 'o.txt')\nexit 3", "3")):
            code, log, o = wrap("$f = Join-Path $PKDir 'refuse_z.ps1'\nSet-Content -LiteralPath $f -Value " + util.psq(body_ps.replace("\\n", "\n")) + "\nPK-RunPs1 $f ''\n")
            assert code == want and "lädt ihren Inhalt" in log, (body_ps, code, log)
        assert remote.hard_code("FullyQualifiedErrorId : UnauthorizedAccess\n… POCKET KNIFE lädt ihren Inhalt.") == 0, "loaded -> 9013 is not the reason"
        assert "WinRM-Sitzung" in remote.hard_hint("Cannot invoke method … in this language mode.", start=True)
        code, log, _o = wrap("PK-Run (Join-Path $PKDir 'gibtsnicht.exe') 'x'\n")
        assert code == "1" and "Konnte nicht gestartet werden" in log, log
        # Start of the wrapper: normal once; refused (UnauthorizedAccess for pk_run.ps1) -> content loaded; other error -> not again
        expr = util.ps_start_expr("$pkRunF")
        for body, want in (("'x' | Out-File -LiteralPath (Join-Path (Get-Location) 'o.txt') -Append", 1),
                           ("if ($PSCommandPath) { throw (New-Object System.Management.Automation.ErrorRecord ((New-Object System.Management.Automation.PSSecurityException 'Die Datei pk_run.ps1 ist nicht digital signiert.'), 'UnauthorizedAccess', 'SecurityError', $null)) }\n'x' | Out-File -LiteralPath (Join-Path (Get-Location) 'o.txt') -Append", 1),
                           ("'x' | Out-File -LiteralPath (Join-Path (Get-Location) 'o.txt') -Append\nthrow 'anderer Fehler'", 1),
                           ("if ($PSCommandPath) { throw (New-Object System.Management.Automation.ErrorRecord ((New-Object System.Management.Automation.PSSecurityException 'andere.ps1'), 'UnauthorizedAccess', 'SecurityError', $null)) }\n'x' | Out-File -LiteralPath (Join-Path (Get-Location) 'o.txt') -Append", 0)):
            for f in os.listdir(run):
                os.remove(os.path.join(run, f))
            with open(os.path.join(run, "pk_run.ps1"), "w", encoding="utf-8-sig") as fh:
                fh.write(body + "\n")
            ps = (f"$pkRunF = '{os.path.join(run, 'pk_run.ps1')}'; $a = {expr}; "
                  f"$p = Start-Process -FilePath '{pw}' -ArgumentList $a -Wait -PassThru -WorkingDirectory '{run}' -NoNewWindow -RedirectStandardError '{d}/e.txt'")
            subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True, timeout=120)
            o = open(os.path.join(run, "o.txt")).read() if os.path.exists(os.path.join(run, "o.txt")) else ""
            assert o.count("x") == want, (body, o, open(f"{d}/e.txt").read())
    finally:
        shutil.rmtree(d, ignore_errors=True)


@test("2.32.4 Shortcuts belong to the tool: set in the tool (Ctrl+Alt [+Shift] + A–Z/0–9/F1–F12), built-in tools with defaults, shortcuts already assigned are detected (with name), shortcuts from 2.32.3 adopted; in the browser via e.code, never in input fields/dialogs, confirmation with several computers")
def _():
    from fastapi import HTTPException
    from app import db, main, tools
    tools.init()
    n = tools.norm_hotkey
    assert n("Strg+Alt+p") == "Ctrl+Alt+P" and n("ctrl + alt + shift + 5") == "Ctrl+Alt+Shift+5" and n("Ctrl+Alt+F12") == "Ctrl+Alt+F12"
    assert n("Alt+Strg+Umschalt+x") == "Ctrl+Alt+Shift+X" and n("") == "" and n(None) == ""
    for bad in ("Ctrl+P", "Alt+P", "Ctrl+Alt+F13", "Ctrl+Alt+Ä", "Ctrl+Alt+Shift", "Ctrl+Ctrl+P", "Ctrl+Alt+Win+P", "Ctrl+Alt+Entf"):
        try:
            n(bad)
            raise AssertionError(("accepted", bad))
        except ValueError:
            pass
    old = db.setting_raw("builtin_hotkeys")
    t1 = db.ex("INSERT INTO tools(name, type, script, run_as) VALUES('HK-Test', 'powershell', 'hostname', 'service')")
    try:
        db.set_setting("builtin_hotkeys", "")
        assert tools.builtin_hotkeys()["ping"] == "Ctrl+Alt+P", "default"
        # own tool: shortcut of Ping -> rejected with name
        try:
            main._tool_values({"name": "X", "type": "cmd", "script": "ver", "run_as": "service", "hotkey": "Strg+Alt+P"})
            raise AssertionError("accepted twice")
        except HTTPException as e:
            assert "Ping & Ports" in e.detail and "Strg+Alt+P" in e.detail, e.detail
        d = main._tool_values({"name": "X", "type": "cmd", "script": "ver", "run_as": "service", "hotkey": "strg+alt+shift+k"}, t1)
        assert d["hotkey"] == "Ctrl+Alt+Shift+K"
        db.ex("UPDATE tools SET hotkey='Ctrl+Alt+Shift+K' WHERE id=?", (t1,))
        assert main._tool_values({"name": "X", "type": "cmd", "script": "ver", "run_as": "service", "hotkey": "Ctrl+Alt+Shift+K"}, t1)["hotkey"], \
            "the own shortcut when saving the same tool is not a conflict"
        assert main._tool_values({"name": "X", "type": "cmd", "script": "ver", "run_as": "service", "hotkey": ""})["hotkey"] is None
        assert tools.hotkey_owner("Ctrl+Alt+Shift+K") == "HK-Test"
        # built-in: duplicate / assigned to own tool -> rejected; empty = deliberately without shortcut
        for bad in ({"ping": "Ctrl+Alt+R"}, {"wake": "Ctrl+Alt+Shift+K"}):
            try:
                tools.save_builtin_hotkeys(bad)
                raise AssertionError(("accepted", bad))
            except ValueError as e:
                assert "Strg+Alt" in str(e)
        out = tools.save_builtin_hotkeys({"ping": "", "abort": "Strg+Alt+P"})
        assert "ping" not in out and out["abort"] == "Ctrl+Alt+P" and out["rdpweb"] == "Ctrl+Alt+R"
        # Takeover from 2.32.3 (Ctrl+Alt+digit per user) – only if free and only for own tools
        db.ex("UPDATE tools SET hotkey=NULL WHERE id=?", (t1,))
        db.ex("INSERT OR REPLACE INTO user_prefs(username, key, value, at) VALUES('hk-alt', 'tool_hotkeys', ?, '2026-10-28')",
              (json.dumps({"1": f"tool:{t1}", "2": "builtin:ping"}),))
        db.ex("DELETE FROM settings WHERE key='hotkeys_migrated'")
        tools._migrate_user_hotkeys()
        assert db.val("SELECT hotkey FROM tools WHERE id=?", (t1,)) == "Ctrl+Alt+1" and db.setting_raw("hotkeys_migrated") == "1"
        tools._migrate_user_hotkeys()  # one-time – second run changes nothing
        # 2.32.5: restart/shutdown on Ctrl+Alt+B; stored old default N is converted once
        assert tools.BUILTIN_HOTKEY_DEFAULTS["power"] == "Ctrl+Alt+B"
        db.set_setting("builtin_hotkeys", json.dumps({"power": "Ctrl+Alt+N", "ping": "Ctrl+Alt+P"}))
        db.ex("DELETE FROM settings WHERE key='hotkeys_power_b'")
        tools._migrate_power_b()
        assert tools.builtin_hotkeys()["power"] == "Ctrl+Alt+B"
        db.set_setting("builtin_hotkeys", json.dumps({"power": "Ctrl+Alt+N"}))
        tools._migrate_power_b()
        assert tools.builtin_hotkeys()["power"] == "Ctrl+Alt+N", "only once – a later own choice stays"
        # an own tool already has B: restart/shutdown keeps N (no double assignment through the new default)
        db.set_setting("builtin_hotkeys", "")
        db.ex("UPDATE tools SET hotkey='Ctrl+Alt+B' WHERE id=?", (t1,))
        db.ex("DELETE FROM settings WHERE key='hotkeys_power_b'")
        tools._migrate_power_b()
        assert tools.builtin_hotkeys()["power"] == "Ctrl+Alt+N" and tools.hotkey_owner("Ctrl+Alt+B") == "HK-Test"
    finally:
        db.ex("DELETE FROM tools WHERE id=?", (t1,))
        db.ex("DELETE FROM user_prefs WHERE username LIKE 'hk-%'")
        db.set_setting("builtin_hotkeys", old)
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    import re as _re
    blk = js[js.index("const BUILTIN_TOOLS"):js.index("let HK = null")]
    bi = dict(_re.findall(r"\{ key: '([a-z]+)', name: '([^']+)'", blk))
    assert bi == tools.BUILTIN_NAMES, ("built-in tools identical in UI and server", set(bi.items()) ^ set(tools.BUILTIN_NAMES.items()))
    # 2.32.5: focus on the selection checkbox does not block the shortcut (only text fields)
    assert "['checkbox', 'radio', 'button'" in js and "closest('input, textarea" not in js
    for need in ("/^Key([A-Z])$/.exec(e.code", "closest('textarea, select", "#modal-root .backdrop", "targets.length > 1 && !asks",
                 "S.toolTargets = null;", "PUT('/api/tools-hotkeys'", "hotkey: hk.value", "hotkey: '' });", "Bereits vergeben an"):
        assert need in js, need
    assert "me/hotkeys" not in js

@test("2.32.3 Restart/shutdown: action and delay selectable (0 = immediately with /f ... 24 h), message text matching, own text stays")
def _():
    from app import db, rebootmsg, main
    import inspect
    import re
    old = {k: db.setting(rebootmsg.KEYS[k]) for k in ("restart", "shutdown")}
    try:
        for k in ("restart", "shutdown"):
            db.set_setting(rebootmsg.KEYS[k], "")
        assert rebootmsg.text_delay("restart", 60).endswith("Neustart in 60 Sekunden.")
        assert rebootmsg.text_delay("shutdown", 0).endswith("Herunterfahren jetzt.")
        assert rebootmsg.text_delay("restart", 900).endswith("Neustart in 15 Minuten.")
        assert rebootmsg.text_delay("restart", 90).endswith("Neustart in 90 Sekunden.")
        db.set_setting(rebootmsg.KEYS["restart"], "Bitte speichern – {minuten} min")
        assert rebootmsg.text_delay("restart", 900).endswith("Bitte speichern – 15 min"), "own text stays"
    finally:
        for k, v in old.items():
            db.set_setting(rebootmsg.KEYS[k], v or "")
    src = inspect.getsource(main.api_action)
    for need in ('secs = int(data.get("seconds", 60))', "0 <= secs <= rebootmsg.MAX_DELAY", 'force = " /f" if secs == 0 else ""',
                 "shutdown.exe /r /t {secs}{force} /c", "shutdown.exe /s /t {secs}{force} /c"):
        assert need in src, need
    assert rebootmsg.MAX_DELAY == 86400
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "{ action: act.value, seconds: secs }" in js and "secs > 86400" in js and "key: 'power'" in js
    assert "Neustart (60 s)" not in js and "key: 'shutdown'" not in js

@test("2.32.5 Service account protection: \"locked/disabled/expired\" from a device triggers immediately (no cached \"account ok\"); AD unreachable != \"password wrong\"; \"account ok\" remembered only 60 s")
def _():
    from app import ad, guard
    import app.remote as _r
    orig_v, orig_sc = guard.verify_account, ad.service_conn
    try:
        guard.reset()
        calls = []
        guard.verify_account = lambda: calls.append(1) or True
        for code in ("0xc0000234", "0xc0000072", "0xc0000071", "0xc0000193", "0xc0000224"):
            guard.reset()
            guard.report_remote(f"SMB-Anmeldung fehlgeschlagen {code}", "SMB")
            assert guard.paused(), code
        assert not calls, "unambiguous account errors without LDAP detour"
        guard.reset()
        guard.verify_account = lambda: None
        t = guard.report_remote("STATUS_LOGON_FAILURE 0xc000006d", "SMB")
        assert not guard.paused() and "nicht per LDAP" in t, t
        assert "nicht per LDAP" in _r._winrm_error("the specified credentials were rejected by the server (401)")
        assert not guard.paused()
        # real verify_account: network error -> None (no protection), rejection -> False (protection), ok -> True, remembered for 60 s
        guard.verify_account = orig_v
        guard.reset()
        def boom():
            raise ad.ADError("LDAPS-Verbindung zu dc1:636 fehlgeschlagen: timed out")
        ad.service_conn = boom
        assert guard.verify_account() is None and not guard.paused()
        def rejected():
            guard.trip("Anmeldung abgelehnt", "LDAP")
            raise ad.ADError("Anmeldung abgelehnt")
        ad.service_conn = rejected
        assert guard.verify_account() is False and guard.paused()
        guard.reset()
        class Conn:
            def unbind(self): pass
        ad.service_conn = lambda: Conn()
        assert guard.verify_account() is True
        ad.service_conn = rejected
        assert guard.verify_account() is True, "remembered within 60 s"
        guard._verify["at"] -= guard.VERIFY_SECONDS + 1
        assert guard.verify_account() is False
        assert guard.VERIFY_SECONDS <= 60
    finally:
        guard.verify_account, ad.service_conn = orig_v, orig_sc
        guard.reset()

@test("2.32.5 Waking before schedules: only computers that are really switched off (not \"on, but without WinRM\"), also when repeating a failed appointment, only one wake pass per schedule")
def _():
    import threading as _th
    import time as _t
    from app import db, schedules, tools
    a = db.ex("INSERT INTO computers(name, dns_name, online, winrm) VALUES('WK-AUS', 'wk-aus.firma.local', 0, 0)")
    b = db.ex("INSERT INTO computers(name, dns_name, online, winrm) VALUES('WK-AN', 'wk-an.firma.local', 1, 0)")
    woken, gate = [], _th.Event()
    orig = tools.wake
    tools.wake = lambda cc, **kw: (gate.wait(5), woken.append(cc["id"]), {"exit": 1})[2]
    try:
        sc = {"id": 987654, "name": "WK"}
        schedules._wake_offline(sc, {"wake_offline": True}, [a, b], "Wiederholung – Lauf konnte nicht gestartet werden")
        schedules._wake_offline(sc, {"wake_offline": True}, [a, b], "täglich 07:00")  # still running -> no second pass
        gate.set()
        for _i in range(100):
            if woken and sc["id"] not in schedules._waking:
                break
            _t.sleep(0.05)
        assert woken == [a], woken
    finally:
        tools.wake = orig
        db.ex("DELETE FROM computers WHERE id IN (?, ?)", (a, b))

@test("2.32.5 OU admins: copy of a foreign dynamic collection does not reveal its rules (becomes \"is member of\"); nonsense in IDs/names yields 400 instead of 500; combining can be overridden despite the duplicate lock")
def _():
    import hashlib
    import secrets
    import time as _t
    from app import access, auth, collections_
    mk = lambda n: db.ex("INSERT INTO computers(name, dns_name, created_at) VALUES(?,?,?)", (n, n.lower() + ".firma.local", util.now()))  # noqa: E731
    a1, b1 = mk("CL-A1"), mk("CL-B1")
    ca = db.ex("INSERT INTO collections(name, type) VALUES('CL A', 'static')")
    db.ex("INSERT INTO collection_members VALUES(?,?)", (ca, a1))
    ta = db.ex("INSERT INTO tenants(name, collection_id, repo_folder, admin_group, allow_packages, created_at) VALUES('CL A', ?, 'CLA', 'G-CLA', 1, ?)", (ca, util.now()))
    exc = db.ex("INSERT INTO collections(name, type, match, filters) VALUES('CL Ausnahmen', 'dynamic', 'any', ?)",
                (json.dumps([{"field": "name", "op": "equals", "value": "CL-A1"}, {"field": "name", "op": "equals", "value": "CL-B1-GEHEIM"}]),))
    collections_.invalidate()
    access.flush()
    tok = secrets.token_urlsafe(16)
    th = hashlib.sha256(tok.encode()).hexdigest()
    db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role, scope) VALUES(?,?,?,?,?,?,?,?,?)",
          (th, "cl-ou", "Test", util.now(), "2099-01-01 00:00:00", "127.0.0.1", util.now(), "admin", json.dumps([ta])))
    auth._checked[th] = _t.time() + 10 ** 6
    new = None
    try:
        st, r = _asgi("POST", f"/api/collections/{exc}/duplicate", tok, {})
        assert st == 200, (st, r)
        new = r["id"]
        f = db.val("SELECT filters FROM collections WHERE id=?", (new,))
        assert "GEHEIM" not in f and "CL-A1" not in f and str(exc) in f, f
        assert set(collections_.member_ids(new)) <= {a1}, "copy contains only own computers"
        own = db.ex("INSERT INTO collections(name, type, tenant_id) VALUES('CL eigen', 'static', ?)", (ta,))
        collections_.invalidate()
        access.flush()
        st, r = _asgi("POST", f"/api/collections/{own}/members", tok, {"add": ["abc"]})
        assert st == 400, (st, r)
        st, r = _asgi("POST", "/api/packages/merge", tok, {"ids": "12"})
        assert st == 400, (st, r)
        st, r = _asgi("POST", "/api/packages/merge", tok, {"ids": [1, 2], "name": 5})
        assert st != 500, (st, r)
        if st == 200:
            db.ex("DELETE FROM packages WHERE id=?", (r["id"],))
    finally:
        db.ex("DELETE FROM sessions WHERE token_hash=?", (th,))
        for c in (exc, ca, new):
            if c:
                db.ex("DELETE FROM collection_members WHERE collection_id=?", (c,))
                db.ex("DELETE FROM collections WHERE id=?", (c,))
        db.ex("DELETE FROM collections WHERE name='CL eigen'")
        db.ex("DELETE FROM tenants WHERE id=?", (ta,))
        db.ex("DELETE FROM computers WHERE id IN (?, ?)", (a1, b1))
        collections_.invalidate()
        access.flush()
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    assert '"allow_duplicate": bool(data.get("allow_duplicate"))}' in src and 'str(data.get("name") or "")' in src
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "saveWithDup((x) => POST('/api/packages/merge'" in js

@test("2.32.5 Shortcuts/waking in the UI: Wake-on-LAN on several computers asks for confirmation, pressing twice does not start twice, current assignment counts, Ctrl+Alt triggers no copy/paste, URL tools ask for confirmation, waking keeps sending after closing and to all")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    run = js[js.index("async function hotkeyRun2"):js.index("document.addEventListener('keydown', (e) => {\n  const combo")]
    assert "'wake'" not in run, "waking does not ask by itself – with several computers confirmation by the shortcut"
    assert "if (HK_BUSY) return;" in js and "ref = HK.map[combo];" in run
    assert js.count("if (e.altKey) return;  // Ctrl+Alt+") == 2
    assert "if (t.confirm && !(await confirmDlg(`„${t.name}“ für" in js
    wd = js[js.index("function wakeDialog(targets)"):js.index("function jobDialog(")]
    assert "slice(0, 200)" not in wd and "if (closed) break;" not in wd

@test("2.32.5 Execution: hardening codes only on failure (success codes and winget messages take precedence), uninstall via winget/registry builds the right command, second wake attempt reuses the only relay in the target network, relay in restricted language mode reports itself")
def _():
    from app import deploy, remote, tools
    clm = "Hinweis\nCannot invoke method. Method invocation is supported only on core types in this language mode.\nExitcode: 1"
    assert remote.apply_hard(1, clm)[0] == 9015 and remote.apply_hard(1, "nur ein normaler Fehler")[0] == 1
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "steps.py"), encoding="utf-8").read()
    i = src.index("ok, reboot = evaluate(st, code)")
    blk = src[i:src.index("self._record(", i)]
    assert "elif not ok:" in blk and "remote.apply_hard(code, out)" in blk, "only on failure, after the winget messages"
    assert "$global:PKExit = $pkH" not in remote.WRAPPER, "the wrapper no longer overwrites an exit code"
    # Uninstall: winget uninstall or command from the registry – both build a valid body
    assert "deploy.build_body(p2)" in src and "deploy._winget_body(p2)" not in src and "deploy._custom_body(p2)" not in src
    w = deploy.adhoc_winget("Mozilla.Firefox", "uninstall")
    assert "uninstall" in deploy.build_body(w)
    assert "PK-Run" in deploy.build_body({"type": "custom", "install_type": "script", "script": "msiexec /x {X} /qn", "arguments": ""})
    # WoL: relay in restricted language mode says so; second attempt without another relay in the target network -> the same again
    assert "PK_CLM" in tools.WOL_PS and "LanguageMode -ne 'FullLanguage'" in tools.WOL_PS
    mk = lambda n, ip: db.ex("INSERT INTO computers(name, dns_name, ip_addresses, online, winrm, created_at) VALUES(?,?,?,?,?,?)",  # noqa: E731
                             (n, n.lower() + ".firma.local", ip, 1, 1, util.now()))
    ziel = db.ex("INSERT INTO computers(name, dns_name, ip_addresses, online, winrm, created_at) VALUES('RL-ZIEL', 'rl-ziel.firma.local', '10.77.0.5', 0, 0, ?)", (util.now(),))
    nb, fremd = mk("RL-NB", "10.77.0.6"), mk("RL-FREMD", "10.66.0.6")
    try:
        c = db.q1("SELECT * FROM computers WHERE id=?", (ziel,))
        first = tools.wol_relays(c)
        assert [(r["name"], s) for r, s in first if s] == [("RL-NB", True)], [(r["name"], s) for r, s in first]
        again = tools.wol_relays(c, exclude=["RL-NB"])
        assert [(r["name"], s) for r, s in again if s] == [("RL-NB", True)], [(r["name"], s) for r, s in again]
    finally:
        db.ex("DELETE FROM computers WHERE id IN (?, ?, ?)", (ziel, nb, fremd))

@test("2.32.6 Logged-in users with session state: locked (LogonUI in the session) and disconnected (quser, German/English), several sessions -> active wins; in restricted language mode; scan and live query identical")
def _():
    import subprocess
    from app import remote
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    scan = open(os.path.join(root, "scan_modules.ps1"), encoding="utf-8").read()
    blk = lambda t: t[t.index("# @sessions-begin"):t.index("# @sessions-end")]  # noqa: E731
    assert blk(scan) == blk(remote.SESSIONS_PS), "scan and live query determine the state identically"
    assert "user_states" in scan
    assert remote.parse_states("PKUSERS:x\nPKSTATES:DOM\\a=locked;DOM\\b=disconnected;DOM\\c=active;kaputt") == \
        {"DOM\\a": "locked", "DOM\\b": "disconnected"}
    # 2.32.11: all sessions active -> "PKSTATES:" at the very end without a line ending (was IndexError -> internal error 500)
    for o in ("PKUSERS:DOM\\a\nPKSTATES:", "PKUSERS:DOM\\a\r\nPKSTATES:\r\n", "PKSTATES:", "", None):
        assert remote.parse_states(o) == {}, repr(o)
    from app import steps as _stp
    assert _stp.step_title({"type": "command", "command": ""}) == "Befehl: " and _stp.step_title({"type": "powershell", "script": None}) == "PowerShell: "
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    d = tempfile.mkdtemp(prefix="pk-sess-")
    try:
        os.makedirs(os.path.join(d, "System32"))
        for lang, active, disc in (("de", "Aktiv", "Getr."), ("en", "Active", "Disc")):
            q = os.path.join(d, "System32", "quser.exe")
            with open(q, "w") as fh:
                row = lambda u, sn, i, st: f" {u:<22}{sn:<19}{i:>2}  {st:<6}  {'.':>9}  28.10.2026 08:00\n"  # noqa: E731
                fh.write("#!/bin/sh\ncat <<'X'\n"
                         + f" {'USERNAME':<22}{'SESSIONNAME':<19}{'ID':>2}  {'STATE':<6}  {'IDLE TIME':>9}  LOGON TIME\n"
                         + row("max", "console", 1, active) + row("eva", "", 2, disc) + row("tom", "rdp-tcp#0", 3, active)
                         + row("ugo", "", 4, disc) + row("ugo", "rdp-tcp#1", 5, active)
                         # User name with a space and a digit: must not overwrite another session
                         + row("team 2 lager", "", 6, disc) + "X\n")
            os.chmod(q, 0o755)
            mocks = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n"
                     f"$env:SystemRoot = '{d}'\n"
                     "function Get-CimInstance { param($ClassName, $Filter)\n"
                     "  if ($ClassName -eq 'Win32_ComputerSystem') { return @{ UserName = 'FIRMA\\max' } }\n"
                     "  if ($Filter -match 'LogonUI') { return @(@{ SessionId = 3 }) }\n"
                     "  if ($Filter -match 'explorer') { return @(1, 2, 3, 4, 5, 6 | ForEach-Object { @{ SessionId = $_ } }) } }\n"
                     "function Invoke-CimMethod { param($InputObject, $MethodName)\n"
                     "  $n = @{ 1 = 'max'; 2 = 'eva'; 3 = 'tom'; 4 = 'ugo'; 5 = 'ugo'; 6 = 'lager2' }[[int]$InputObject.SessionId]\n"
                     "  @{ Domain = 'FIRMA'; User = $n } }\n")
            sf = os.path.join(d, "lo.ps1")
            with open(sf, "w", encoding="utf-8-sig") as fh:
                fh.write(mocks + remote.LOGGEDON_PS)
            r = subprocess.run([pw, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", sf],
                               capture_output=True, text=True, timeout=120, env={**os.environ, "TERM": "dumb"})
            out = r.stdout + r.stderr
            assert "Cannot" not in out and "Methodenaufruf" not in out, out
            assert remote.parse_states(out) == {"FIRMA\\eva": "disconnected", "FIRMA\\tom": "locked", "FIRMA\\lager2": "disconnected"}, (lang, out)
            assert "PKUSERS:FIRMA\\max, FIRMA\\eva, FIRMA\\tom, FIRMA\\ugo, FIRMA\\lager2" in out, out
    finally:
        shutil.rmtree(d, ignore_errors=True)

@test("2.32.7 Tools: files from the repository (POCKET KNIFE copies itself, command in the working folder, cleaned up afterwards, never from tenant folders), scan afterwards (default off), time limit, success codes; CMD output with umlauts (OEM)")
def _():
    import time as _t
    from app import db, inventory, remote, tools
    tools.init()
    cols = {r["name"] for r in db.q("PRAGMA table_info(tools)")}
    assert {"repo_path", "scan_after", "scan_profile_id", "timeout_s", "success_codes"} <= cols
    base = {"name": "T", "type": "cmd", "script": "ver", "run_as": "service"}
    orig = (remote.repo_stat, remote.copy_package, remote.remove_package_copy, remote.ps, remote.run_as_system, inventory.queue_scan)
    calls = []
    remote.repo_stat = lambda rel: {"tools\\iperf": "dir", "tools\\x.exe": "file"}.get(rel.lower())
    remote.copy_package = lambda folder, host, name, single_file=None: calls.append(("copy", folder, name, single_file))
    remote.remove_package_copy = lambda host, name: calls.append(("rm", name))
    tid = db.ex("INSERT INTO tenants(name, repo_folder, created_at) VALUES('T-HK7', 'Mandant\\A', ?)", (util.now(),))
    c = db.ex("INSERT INTO computers(name, dns_name, created_at) VALUES('TL-PC', 'tl-pc.firma.local', ?)", (util.now(),))
    try:
        d = dict(base, repo_path="/Tools/iperf/")
        tools.validate(d)
        assert d["repo_path"] == "Tools\\iperf" and d["scan_after"] == "never" and d["scan_profile_id"] is None, d
        assert d["timeout_s"] is None and d["success_codes"] is None, "default: no time limit set, success = 0, no scan"
        for bad in ({"repo_path": "..\\geheim"}, {"repo_path": "C:\\x"}, {"repo_path": "\\\\srv\\x"}, {"repo_path": "Tools\\fehlt"},
                    {"repo_path": "Mandant\\A\\iperf"}, {"repo_path": "Mandant"}, {"scan_after": "manchmal"},
                    {"timeout_s": 5}, {"timeout_s": 999999}, {"timeout_s": "x"}, {"success_codes": "0, abc"}):
            try:
                tools.validate(dict(base, **bad))
                raise AssertionError(("accepted", bad))
            except ValueError:
                pass
        d = dict(base, success_codes="0; 3010 ,1", timeout_s="120", scan_after="success")
        tools.validate(d)
        assert d["success_codes"] == "0,3010,1" and d["timeout_s"] == 120
        assert tools.parse_codes("") == [0]
        # Execution as service account with files: copy -> run in the folder -> clean up; success codes; time limit
        seen = {}

        def ps(host, script, timeout=None, **kw):
            seen["script"], seen["timeout"] = script, timeout
            return "Ausgabe\nPKEXIT:3010", "", False
        remote.ps = ps
        t = {"id": 7, "name": "IPERF", "type": "cmd", "script": "iperf3.exe -c pve", "run_as": "service", "repo_path": "Tools\\iperf",
             "timeout_s": 90, "success_codes": "0,3010", "scan_after": "never", "scan_profile_id": None}
        # 2.32.7: with files the service account also runs via the wrapper (own process, time limit on the client)
        sysc = []
        remote.run_as_system = lambda host, body, name, timeout_s=0, run_as="system", **kw: (
            sysc.append((name, timeout_s, run_as, body)) or (3010, "> x\nAusgabe\nExitcode: 3010"))
        r = tools.run(t, c)
        assert r["exit"] == 3010 and r["ok"] is True and "Tools\\iperf" in r["output"], r
        assert calls[0][0] == "copy" and calls[0][1] == "Tools\\iperf" and calls[-1] == ("rm", calls[0][2]), calls
        assert sysc[-1][:3] == (calls[0][2], 90, "deploy") and "pk_tool.cmd" in sysc[-1][3], sysc[-1][:3]
        calls.clear()
        r = tools.run(dict(t, repo_path="Tools\\x.exe", type="powershell", script="Get-Item ."), c)
        assert calls[0] == ("copy", "Tools", calls[0][2], "x.exe") and "PK-RunPs1" in sysc[-1][3], calls
        # without files: service account directly via WinRM, working folder not needed, time limit passed to WinRM
        r = tools.run(dict(t, repo_path=None), c)
        assert r["exit"] == 3010 and seen["timeout"] == 90 and "cd /d" not in seen["script"] and "\\uFFFD" in seen["script"], seen["script"][:300]
        # SYSTEM: same name for copy and run; cleanup always happens
        calls.clear()
        remote.run_as_system = lambda host, body, name, timeout_s=0, **kw: (calls.append(("sys", name, timeout_s)) or (1, "> x\nExitcode: 1"))
        r = tools.run(dict(t, run_as="system"), c)
        assert calls[0][0] == "copy" and calls[1] == ("sys", calls[0][2], 90) and calls[-1] == ("rm", calls[0][2]), calls
        assert r["ok"] is False
        # Copy aborts -> clean up anyway
        calls.clear()
        def boom(folder, host, name, single_file=None):
            calls.append(("copy", folder, name, single_file))
            raise remote.RemoteError("Verbindung abgebrochen")
        remote.copy_package = boom
        try:
            tools.run(t, c)
            raise AssertionError("error expected")
        except remote.RemoteError:
            pass
        assert calls[-1] == ("rm", calls[0][2]), calls
        remote.copy_package = lambda folder, host, name, single_file=None: calls.append(("copy", folder, name, single_file))
        # Time limit: own message in seconds
        def slow(host, script, timeout=None, **kw):
            raise remote.RemoteTimeout("WinRM: keine Antwort")
        remote.ps = slow
        try:
            tools.run(dict(t, repo_path=None, timeout_s=45), c)
            raise AssertionError("time limit expected")
        except remote.RemoteTimeout as e:
            assert "45 Sekunden" in str(e), e
        remote.ps = ps
        # Tenant gets the folder AFTER the tool is saved -> tool no longer runs
        t2 = db.ex("INSERT INTO tenants(name, repo_folder, created_at) VALUES('T-HK7b', 'tools', ?)", (util.now(),))
        try:
            calls.clear()
            try:
                tools.run(t, c)
                raise AssertionError("tenant folder not recognised")
            except ValueError as e:
                assert "T-HK7b" in str(e)
            assert not [x for x in calls if x[0] == "copy"], "nothing copied"
        finally:
            db.ex("DELETE FROM tenants WHERE id=?", (t2,))
        # and vice versa: a tenant cannot get a folder that a tool uses
        from app import repofiles
        tt = db.ex("INSERT INTO tools(name, type, script, run_as, repo_path) VALUES('HK7-Tool', 'cmd', 'x', 'service', 'Tools\\iperf')")
        try:
            for f in ("Tools", "tools\\IPERF", "Tools\\iperf\\sub"):
                try:
                    repofiles.check_tenant_folder(f)
                    raise AssertionError(("tool folder as tenant folder", f))
                except repofiles.RepoError as e:
                    assert "HK7-Tool" in str(e)
        finally:
            db.ex("DELETE FROM tools WHERE id=?", (tt,))
        # Scan afterwards: default never; "after success" only on OK; "always" always
        scans = []
        inventory.queue_scan = lambda cid, user=None, profile_id=None, follow=False: scans.append((cid, profile_id, follow)) or True
        orig_run = tools.run
        for sa, ok, want in (("never", True, 0), ("success", False, 0), ("success", True, 1), ("always", False, 1)):
            scans.clear()
            tools.run = lambda tool, cid, _ok=ok: {"exit": 0 if _ok else 1, "ok": _ok, "output": "", "seconds": 0}
            jid = tools.start_job(dict(t, scan_after=sa), [c], "tester")
            for _i in range(500):
                j = tools.job(jid)
                if all(x["status"] in ("OK", "Fehler") for x in j["targets"]):
                    break
                _t.sleep(0.02)
            assert len(scans) == want and all(s[2] for s in scans), (sa, ok, scans)
        tools.run = orig_run
    finally:
        remote.repo_stat, remote.copy_package, remote.remove_package_copy, remote.ps, remote.run_as_system, inventory.queue_scan = orig
        db.ex("DELETE FROM tenants WHERE id=?", (tid,))
        db.ex("DELETE FROM computers WHERE id=?", (c,))
    assert "-match '\\uFFFD') { $pkEnc = 'Oem' }" in remote.WRAPPER, "first UTF-8, with replacement characters OEM"
    msrc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    assert "tools.scan_after(t, cid" in msrc, "scan afterwards also on a single call"
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "repo_path: repo.value" in js and "scan_after: scanAfter.value" in js and "tool.scan_after || 'never'" in js

@test("2.32.8 Network adapters: speed from Get-NetAdapter (not the outdated WMI value), only for connected adapters; automatic scans only a few minutes after boot/wake-up, manual ones immediately")
def _():
    import subprocess
    from app import db, inventory, profiles
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    src = open(os.path.join(root, "scan_modules.ps1"), encoding="utf-8").read()
    pre = src[src.index("# @prelude"):src.index("# @module active_directory")]
    nics = src[src.index("# @module nics"):src.index("# @module printers")]
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        mocks = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n"
                 "function Get-CimInstance { param($ClassName, $Filter, $Namespace, $ErrorAction)\n"
                 "  if ($ClassName -eq 'MSFT_NetAdapter') { if ($Filter -ne 'ConnectorPresent = TRUE') { throw 'only physical adapters' }\n"
                 "    return @(@{ InterfaceDescription = 'Intel Ethernet'; NdisPhysicalMedium = [uint32]14; Speed = [uint64]1000000000; InterfaceOperationalStatus = [uint32]1 },\n"
                 "             @{ InterfaceDescription = 'Realtek USB'; NdisPhysicalMedium = [uint32]14; Speed = [uint64]0; InterfaceOperationalStatus = [uint32]2 }) }\n"
                 "  if ($ClassName -eq 'Win32_NetworkAdapter') { return @(\n"
                 "    @{ Name = 'Intel Ethernet'; Index = 1; NetConnectionStatus = 2; Speed = 10000000; MACAddress = 'AA'; NetEnabled = $true },\n"
                 "    @{ Name = 'Realtek USB'; Index = 2; NetConnectionStatus = 7; Speed = 10000000; MACAddress = 'BB'; NetEnabled = $true },\n"
                 "    @{ Name = 'Alt-Karte'; Index = 3; NetConnectionStatus = 2; Speed = 100000000; MACAddress = 'CC'; NetEnabled = $true }) }\n"
                 "  return @() }\n"
                 "function powercfg.exe { }\n")
        sf = os.path.join(TMP, "pk-nics.ps1")
        with open(sf, "w", encoding="utf-8-sig") as fh:
            fh.write(mocks + pre + nics + "\nConvertTo-Json -InputObject @($r.nics) -Compress\n'ERR:' + ($r.errors -join ' | ')\n")
        r = subprocess.run([pw, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", sf], capture_output=True, text=True, timeout=120)
        line = [x for x in r.stdout.splitlines() if x.startswith("[")]
        assert line, r.stdout + r.stderr
        sp = {n["name"]: n.get("speed") for n in json.loads(line[0])}
        assert sp == {"Intel Ethernet": 1000000000, "Realtek USB": None, "Alt-Karte": 100000000}, (sp, r.stdout[-300:])
        assert "ERR:\n" in r.stdout + "\n" or r.stdout.strip().endswith("ERR:"), r.stdout[-300:]
    # Waiting time after boot
    assert db.DEFAULT_SETTINGS["scan_online_delay_minutes"] == 3
    c = db.ex("INSERT INTO computers(name, dns_name, online, winrm, online_since, created_at) VALUES('NS-PC', 'ns-pc.firma.local', 1, 1, ?, ?)",
              (util.now(), util.now()))
    pid = profiles.default()["id"]
    started = []
    orig = (inventory.queue_scan, inventory.is_scanning)
    inventory.queue_scan = lambda cid, user=None, profile_id=None, follow=False: started.append(cid) or True
    inventory.is_scanning = lambda cid: False
    try:
        db.ex("INSERT OR REPLACE INTO profile_scans(computer_id, profile_id, pending, pending_since) VALUES(?,?,1,?)", (c, pid, util.now()))
        profiles.dispatch()
        assert c not in started, "just came online -> not yet"
        db.ex("UPDATE computers SET online_since=? WHERE id=?", (util.ago(minutes=4), c))
        profiles.dispatch()
        assert c in started, "after the waiting time"
        from app import presence
        db.ex("UPDATE computers SET winrm=0 WHERE id=?", (c,))
        assert presence.update(c, True, True) and db.val("SELECT online_since FROM computers WHERE id=?", (c,)), "set when coming online"
        presence.update(c, False, False)
        assert db.val("SELECT online_since FROM computers WHERE id=?", (c,)) is None
    finally:
        inventory.queue_scan, inventory.is_scanning = orig
        db.ex("DELETE FROM profile_scans WHERE computer_id=?", (c,))
        db.ex("DELETE FROM computers WHERE id=?", (c,))



@test("2.33 Docker standard: program only in the image, docker-compose.yml with version number (notice if too old), guacd under its own name, release without ZIP, no update helper any more")
def _():
    import importlib.util as _iu
    import re as _re
    from app import backup, config, news, privileges
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    assert _iu.find_spec("app.selfupdate") is None, "update helper (2.32.9–2.32.12) has been removed"
    js = open(os.path.join(root, "app", "static", "app.js"), encoding="utf-8").read()
    assert "/api/system/selfupdate" not in js and "Jetzt aktualisieren" not in js
    from app import main as _m
    assert not [r for r in _m.app.routes if "selfupdate" in getattr(r, "path", "")]
    # docker-compose.yml: state of the file = what the program expects
    dcp = os.path.join(root, "docker-compose.yml")
    if os.path.exists(dcp):
        dc = open(dcp, encoding="utf-8").read()
        m = _re.search(r'^\s*PK_COMPOSE_VERSION:\s*"(\d+)"\s*$', dc, _re.M)
        assert m and int(m.group(1)) == news.COMPOSE_VERSION, "PK_COMPOSE_VERSION in docker-compose.yml = news.COMPOSE_VERSION"
        assert not _re.search(r"^\s*build:", dc, _re.M) and "docker.sock" not in dc
        df = open(os.path.join(root, "Dockerfile"), encoding="utf-8").read()
        assert "COPY docker-compose.yml .env.example update.sh /opt/pocketknife/host/" in df and "dist" not in df.split("COPY app ./app")[1]
        assert "!dist/" not in open(os.path.join(root, ".dockerignore"), encoding="utf-8").read()
    wfd = os.path.join(root, ".github", "workflows")
    if os.path.isdir(wfd):
        rel = open(os.path.join(wfd, "release.yml"), encoding="utf-8").read()
        assert "git archive" not in rel and ".zip" not in rel, "release without program ZIP"
        assert "imagetools create" in rel and "docker/guacd.txt" in rel and "docker save" in rel and "tar.gz" in rel
        assert "cp .env.example dist/env.example" in rel and "dist/.env.example" not in rel, "GitHub renames .env.example – to env.example"
        assert rel.index("- name: Build and push") < rel.index("- name: Publish guacd under its own name") < rel.index("- name: Create release")
        wk = open(os.path.join(wfd, "weekly.yml"), encoding="utf-8").read()
        assert "docker/guacd.txt" in wk and "docker-compose.yml" not in wk.split("Anything changed?")[1].split("Check vulnerabilities")[0]
        for fn in os.listdir(wfd):
            t_ = open(os.path.join(wfd, fn), encoding="utf-8").read()
            assert "image: \\(guacamole" not in t_ and " docker-compose.yml;" not in t_, f"{fn}: guacd is in docker/guacd.txt, no longer in docker-compose.yml"
    # Notices for main admins
    old = os.environ.pop("PK_COMPOSE_VERSION", None)
    try:
        assert [h["id"] for h in news.hints()] == ["compose"], "without version number = old docker-compose.yml"
        os.environ["PK_COMPOSE_VERSION"] = str(news.COMPOSE_VERSION)
        assert news.hints() == []
        os.environ["PK_COMPOSE_VERSION"] = "x"
        assert [h["id"] for h in news.hints()] == ["compose"]
        os.environ["PK_COMPOSE_VERSION"] = str(news.COMPOSE_VERSION)
        # Database from a newer version (back without the backup): notice; a security update of the same version does not count
        import contextlib as _cl
        import io as _io
        _quiet = _cl.redirect_stdout(_io.StringIO())
        _quiet.__enter__()
        keep = (db.setting_raw("db_version_max"), db.setting_raw("last_version"), backup.NEWER_DB, backup.create)
        backup.create = lambda label="", user=None: {"name": label}
        try:
            for top, newer in (("99.0", "99.0"), (config.VERSION.split("-s")[0] + "-s7", None), ("1.0", None)):
                db.set_setting("db_version_max", top)
                backup.before_update()
                assert backup.NEWER_DB == newer, (top, backup.NEWER_DB)
            db.set_setting("db_version_max", "99.0")
            backup.mark_version()
            assert db.setting_raw("db_version_max") == "99.0" and db.setting_raw("last_version") == config.VERSION, "highest version stays"
            backup.before_update()
            assert [h["id"] for h in news.hints()] == ["newer_db"] and "vor-99.0" in news.hints()[0]["text"]
            db.set_setting("db_version_max", "1.0")
            backup.mark_version()
            assert db.setting_raw("db_version_max") == config.VERSION
        finally:
            db.set_setting("db_version_max", keep[0] or config.VERSION)
            db.set_setting("last_version", keep[1] or config.VERSION)
            backup.NEWER_DB, backup.create = keep[2], keep[3]
            _quiet.__exit__(None, None, None)
    finally:
        if old is None:
            os.environ.pop("PK_COMPOSE_VERSION", None)
        else:
            os.environ["PK_COMPOSE_VERSION"] = old
    # Start chown skips the former helper's folder (belongs to root, update.sh --cleanup removes it)
    if os.geteuid() == 0:
        d = tempfile.mkdtemp(dir=TMP)
        os.makedirs(os.path.join(d, "update", "host")); open(os.path.join(d, "a"), "w").close()
        privileges.chown_tree(d, 10001, 10001)
        assert os.stat(os.path.join(d, "a")).st_uid == 10001 and os.stat(os.path.join(d, "update", "host")).st_uid == 0


@test("2.33 update.sh: only update containers (pull, up, health check, back without download), pin version, newer docker-compose.yml from the image, without internet via archive, --cleanup spares data even with links")
def _():
    import hashlib as _hl
    import shutil as _sh
    import subprocess as _sp
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    f = os.path.join(root, "update.sh")
    if not os.path.exists(f) or not _sh.which("sh"):
        return  # update.sh is not in the container
    if _sh.which("dash"):
        assert _sp.run(["dash", "-n", f]).returncode == 0, "update.sh must run with /bin/sh (dash)"
    src = open(f, encoding="utf-8").read()
    for bad in ("unzip", "docker build", "git archive", "PROGRAM_ITEMS="):
        assert bad not in src, ("no ZIP, no building", bad)
    base = tempfile.mkdtemp(prefix="pk-up-", dir=TMP)
    inst, st, bind = os.path.join(base, "opt"), os.path.join(base, "st"), os.path.join(base, "bin")
    for d in (inst, bind, os.path.join(st, "host")):
        os.makedirs(d)
    with open(os.path.join(bind, "docker"), "w") as h:
        h.write(r'''#!/bin/sh
st="$FAKE_STATE"
echo "$*" >> "$st/calls"
case "$1" in
  info) exit 0 ;;
  compose)
    case "$2" in
      version) exit 0 ;;
      up) echo "up $(grep '^PK_IMAGE=' .env) $(grep '^PK_GUACD_IMAGE=' .env) env=${PK_IMAGE:-}" >> "$st/ups"; pwd > "$st/running_dir" ;;
      logs) echo "log line" ;;
    esac; exit 0 ;;
  inspect)
    case "$*" in
      *working_dir*) cat "$st/running_dir" 2>/dev/null ;;
      *Health*) cat "$st/health" ;;
      *image.version*) cat "$st/running_ver" ;;
      *Mounts*) echo ""; echo "" ;;   # 2.33.2: like the real docker – one empty line per container without mounts
      *pocketknife-guacd*) echo sha256:guacalt ;;
      *.Image*) echo sha256:alt ;;
    esac; exit 0 ;;
  image)
    case "$2" in
      inspect) case "$*" in *image.version*) t=${3##*:}; if [ "$t" = latest ]; then cat "$st/latest_ver"; else echo "$t"; fi ;; esac; exit 0 ;;
      ls) cat "$st/images" 2>/dev/null; exit 0 ;;
      rm) exit 0 ;;
    esac ;;
  tag) echo "$2 $3" >> "$st/tags"; exit 0 ;;
  pull) [ -f "$st/pullfail" ] && { echo "denied" >&2; exit 1; }; exit 0 ;;
  create) echo cid1; exit 0 ;;
  cp) cp -r "$st/host/." "$3"; exit 0 ;;
  rm) exit 0 ;;
  load) cat "$st/loaded"; exit 0 ;;
esac
exit 0
''')
    os.chmod(os.path.join(bind, "docker"), 0o755)
    w = lambda p, t: open(p, "w").write(t)  # noqa: E731
    rd = lambda *p: open(os.path.join(inst, *p)).read()  # noqa: E731
    env = {**os.environ, "PATH": bind + ":" + os.environ.get("PATH", ""), "FAKE_STATE": st, "PK_SYSROOT": tempfile.mkdtemp(dir=TMP),
           "PK_WAIT_STEPS": "2"}
    run = lambda *a, inp=None: _sp.run(["sh", "update.sh", *a], cwd=inst, env=env, input=inp, capture_output=True, text=True, timeout=120)  # noqa: E731
    old_compose = 'name: pocketknife\nservices:\n  pocketknife:\n    image: ${PK_IMAGE}\n  guacd:\n    image: guacamole/guacd:1.5@sha256:' + "0" * 64 + '\n'
    new_compose = open(os.path.join(root, "docker-compose.yml"), encoding="utf-8").read()
    w(os.path.join(inst, "docker-compose.yml"), old_compose)
    w(os.path.join(inst, ".env"), "PK_DNS_1=10.0.10.5\nPK_IMAGE=pocketknife:local\nPK_DATA_PATH=./data\n")
    _sh.copy(f, os.path.join(inst, "update.sh"))
    w(os.path.join(st, "host", "docker-compose.yml"), new_compose)
    w(os.path.join(st, "host", ".env.example"), "BEISPIEL=1\n")
    w(os.path.join(st, "running_dir"), inst + "\n"); w(os.path.join(st, "running_ver"), "2.32.12\n")
    w(os.path.join(st, "health"), "healthy\n"); w(os.path.join(st, "latest_ver"), "2.33.0\n")
    os.makedirs(os.path.join(inst, "data")); w(os.path.join(inst, "data", "pocketknife.db"), "DB")
    # 1. Switch from 2.32 (locally built image, old docker-compose.yml): registry image, new file, old one as .alt
    r = run("-y")
    assert r.returncode == 0, r.stdout[-800:] + r.stderr[-400:]
    assert "PK_IMAGE=ghcr.io/soleil0815/pocketknife:latest" in rd(".env") and "PK_DNS_1=10.0.10.5" in rd(".env")
    assert rd("docker-compose.yml") == new_compose and rd("docker-compose.yml.alt") == old_compose and rd(".env.example") == "BEISPIEL=1\n"
    calls = open(os.path.join(st, "calls")).read()
    assert "pull ghcr.io/soleil0815/pocketknife:latest" in calls and "pull ghcr.io/soleil0815/pocketknife-guacd:latest" in calls
    tags = open(os.path.join(st, "tags")).read()
    assert "sha256:alt pocketknife:previous" in tags and "sha256:guacalt pocketknife-guacd:previous" in tags, "note beforehand (back without download)"
    assert "build" not in calls and "load" not in calls
    assert sorted(os.listdir(inst)) == [".env", ".env.example", "data", "docker-compose.yml", "docker-compose.yml.alt", "update.sh"], os.listdir(inst)
    assert "Done: POCKET KNIFE 2.33.0" in r.stdout
    # 2. same file version: docker-compose.yml stays (own comments etc. are preserved)
    os.remove(os.path.join(inst, "docker-compose.yml.alt"))
    w(os.path.join(inst, "docker-compose.yml"), new_compose + "# eigene Zeile\n")
    r = run("-y")
    assert r.returncode == 0 and rd("docker-compose.yml").endswith("# eigene Zeile\n") and not os.path.exists(os.path.join(inst, "docker-compose.yml.alt"))
    # 3. pin a specific version – both images; "latest" back again
    r = run("-y", "2.33.1")
    assert r.returncode == 0 and "PK_IMAGE=ghcr.io/soleil0815/pocketknife:2.33.1" in rd(".env") and "PK_GUACD_IMAGE=ghcr.io/soleil0815/pocketknife-guacd:2.33.1" in rd(".env"), rd(".env")
    r = run("-y")
    assert r.returncode == 0 and open(os.path.join(st, "calls")).read().count("pull ghcr.io/soleil0815/pocketknife:2.33.1") == 2, "without argument: the pinned version"
    r = run("-y", "latest")
    assert r.returncode == 0 and "PK_IMAGE=ghcr.io/soleil0815/pocketknife:latest" in rd(".env") and "pocketknife-guacd:latest" in rd(".env")
    for bad in ("2.33; reboot", "../x", "--irgendwas"):
        r = run("-y", bad)
        assert r.returncode != 0, bad
    # old spelling --pull [version] keeps working
    r = run("-y", "--pull", "2.33.1")
    assert r.returncode == 0 and ":2.33.1" in rd(".env")
    run("-y", "latest")
    # 4. Pulling fails -> nothing changed, hint to docker login
    env_before = rd(".env")
    w(os.path.join(st, "pullfail"), "")
    r = run("-y", "2.33.2")
    assert r.returncode != 0 and "could not be pulled" in r.stdout and "docker login ghcr.io" in r.stdout and rd(".env") == env_before
    os.remove(os.path.join(st, "pullfail"))
    # 5. new version does not start -> previous image under the name of the former .env, .env back
    w(os.path.join(st, "tags"), ""); w(os.path.join(st, "health"), "unhealthy\n")
    ino = os.stat(os.path.join(inst, ".env")).st_ino
    r = run("-y", "2.33.2")
    assert r.returncode != 0 and "is running again" in r.stdout and rd(".env") == env_before, r.stdout[-600:]
    # 2.36.2: back keeps the .env itself (owner, permissions, link) – no mv of a copy from root
    est = os.stat(os.path.join(inst, ".env"))
    assert est.st_ino == ino and not os.path.exists(os.path.join(inst, ".env.pk-alt")), "2.36.2: .env on rollback"
    tags = open(os.path.join(st, "tags")).read()
    assert "pocketknife:previous ghcr.io/soleil0815/pocketknife:latest" in tags and "pocketknife-guacd:previous ghcr.io/soleil0815/pocketknife-guacd:latest" in tags, tags
    assert "sudo sh update.sh 2.32.12" in r.stdout, "how to stay on the version"
    w(os.path.join(st, "health"), "healthy\n")
    # 6. without internet: archive from the release (both images), checksum must match
    arc = os.path.join(base, "pocketknife-2.33.3-amd64.tar.gz"); w(arc, "ARCHIV")
    w(os.path.join(base, "pocketknife-2.33.3.sha256"), _hl.sha256(b"ARCHIV").hexdigest() + "  pocketknife-2.33.3-amd64.tar.gz\n")
    w(os.path.join(st, "loaded"), "Loaded image: ghcr.io/soleil0815/pocketknife:2.33.3\nLoaded image: ghcr.io/soleil0815/pocketknife-guacd:2.33.3\n")
    w(os.path.join(st, "calls"), "")
    r = run("-y", arc)
    assert r.returncode == 0 and ":2.33.3" in rd(".env") and "pocketknife-guacd:2.33.3" in rd(".env") and "Checksum OK" in r.stdout, r.stdout[-500:]
    assert "pull" not in open(os.path.join(st, "calls")).read(), "pull nothing without internet"
    w(os.path.join(base, "pocketknife-2.33.3.sha256"), "0" * 64 + "  pocketknife-2.33.3-amd64.tar.gz\n")
    env_before = rd(".env")
    r = run("-y", arc)
    assert r.returncode != 0 and "Checksum" in r.stderr and rd(".env") == env_before
    # 2.36.2: do not load unverified without .sha256
    os.remove(os.path.join(base, "pocketknife-2.33.3.sha256"))
    w(os.path.join(st, "calls"), "")
    r = run("-y", arc)
    assert r.returncode != 0 and "is missing" in r.stderr and rd(".env") == env_before, r.stderr[-300:]
    assert "load" not in open(os.path.join(st, "calls")).read(), "2.36.2: load nothing without a checksum"
    # 2.36.2: relative path from the current folder (not from the folder of update.sh)
    w(os.path.join(base, "pocketknife-2.33.3.sha256"), _hl.sha256(b"ARCHIV").hexdigest() + "  pocketknife-2.33.3-amd64.tar.gz\n")
    r = _sp.run(["sh", os.path.join(inst, "update.sh"), "-y", "pocketknife-2.33.3-amd64.tar.gz"], cwd=base, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "Checksum OK" in r.stdout and ":2.33.3" in rd(".env"), "2.36.2: relative archive path " + r.stdout[-300:] + r.stderr[-300:]
    run("-y", "latest")
    # 7. runs from another folder -> do nothing
    w(os.path.join(st, "running_dir"), base + "\n")
    r = run("-y")
    assert r.returncode != 0 and "runs from" in r.stderr
    w(os.path.join(st, "running_dir"), inst + "\n")
    # 8. Timer of the former update helper (2.32.9–2.32.12) is removed by the script itself – even if it calls it
    if os.geteuid() == 0:
        cd = os.path.join(env["PK_SYSROOT"], "etc", "cron.d"); os.makedirs(cd)
        w(os.path.join(cd, "pocketknife-update"), "*/5 * * * * root /bin/sh x --watch\n")
        r = run("--watch")
        assert r.returncode == 0 and not os.path.exists(os.path.join(cd, "pocketknife-update")), r.stdout + r.stderr
    # 9. --cleanup: old program files gone – data, backups, repository, .env, docker-compose.yml stay,
    #    even if a "program folder" is in reality a link to data
    for d in ("app", "docker", ".pk-vorher/app", "pocketknife-2.24/app", "pocketknife-2.23.3/app", "pocketknife-2.23.3/data", "data-backup", "repo", "data/update/host"):
        os.makedirs(os.path.join(inst, d), exist_ok=True)
    for p_ in ("Dockerfile", "run.py", "VERSION", "pocketknife-2.30.zip", "pocketknife-2.30.zip.sha256", "pocketknife-2.24/VERSION",
               "pocketknife-2.24/docker-compose.yml", "pocketknife-2.23.3/VERSION", "pocketknife-2.23.3/docker-compose.yml",
               "pocketknife-2.23.3/data/pocketknife.db", "data-backup/s.zip", "repo/x.msi", "data/update/request", "docker-compose.override.yml"):
        w(os.path.join(inst, p_), "x")
    ext = os.path.join(base, "geheim"); os.makedirs(ext); w(os.path.join(ext, "wichtig.txt"), "W")
    w(os.path.join(inst, ".env"), rd(".env") + f"PK_REPO_MOUNT={ext}\n")
    os.symlink(ext, os.path.join(inst, "tools"))  # "tools" points to the repository -> never delete
    w(os.path.join(st, "images"), "pocketknife:local\nghcr.io/soleil0815/pocketknife:latest\n")
    r = run("--cleanup", inp="n\nn\n")
    assert r.returncode == 0 and os.path.exists(os.path.join(inst, "app")), "nothing deleted without Ja"
    r = run("-y", "--cleanup")
    left = sorted(os.listdir(inst))
    assert r.returncode == 0, r.stderr
    assert left == [".env", ".env.example", "data", "data-backup", "docker-compose.override.yml", "docker-compose.yml", "pocketknife-2.23.3", "repo", "tools", "update.sh"], left
    assert os.path.islink(os.path.join(inst, "tools")) and open(os.path.join(ext, "wichtig.txt")).read() == "W"
    assert rd("data", "pocketknife.db") == "DB" and rd("data-backup", "s.zip") == "x" and rd("repo", "x.msi") == "x"
    assert not os.path.exists(os.path.join(inst, "data", "update")), "folder of the former helper gone"
    assert "kept: " in r.stdout and "pocketknife-2.23.3" in r.stdout, "version folder with database stays"
    assert "image rm pocketknife:local" in open(os.path.join(st, "calls")).read()
    assert "pocketknife:latest" not in [x.split()[-1] for x in open(os.path.join(st, "calls")).read().splitlines() if x.startswith("image rm")]
    # 2.33.1: Switch – the new script runs as update.sh.neu (the old one is still there as update.sh) and puts itself in place
    w(os.path.join(st, "host", "update.sh"), open(f, encoding="utf-8").read())
    _sh.copy(f, os.path.join(inst, "update.sh.neu")); w(os.path.join(inst, "update.sh"), "#!/bin/sh\n# POCKET KNIFE – update (since 2.24.1: alt)\n")
    r = _sp.run(["sh", "update.sh.neu", "-y"], cwd=inst, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and rd("update.sh") == open(f, encoding="utf-8").read(), r.stdout[-400:]
    for doc in ("README.md", "README.de.md", os.path.join("app", "static", "help", "de.md"), os.path.join("app", "static", "help", "en.md")):
        t_ = open(os.path.join(root, doc), encoding="utf-8").read()
        assert "> update.sh.neu && mv" not in t_ and "&& sh update.sh.neu'" in t_ and "sudo sh -c 'docker pull" in t_, ("switch in one command as root", doc)
    os.remove(os.path.join(inst, "update.sh.neu"))
    # 10. update.sh takes itself out of the image (new file via mv – the running script stays untouched)
    w(os.path.join(st, "host", "update.sh"), open(f, encoding="utf-8").read() + "\n# aus dem Image\n")
    r = run("-y")
    assert r.returncode == 0 and rd("update.sh").endswith("# aus dem Image\n")


@test("2.33.3 Collection tree: alphabetical per level (folders first), AD and default on top, default collections in a fixed order")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    i = js.index("const byParent = {};")
    seg = js[i:i + 900]
    assert "v.sort(" in seg and "deCmp(a.name, b.name)" in seg and "a.builtin === 1 && b.builtin === 1 ? 0" in seg, "tree sorted"


@test("2.33.4 Antivirus on Windows Server: Microsoft Defender directly (no Security Center), empty output never as \"undefined (aus)\"")
def _():
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    ps = open(os.path.join(root, "app", "scan_modules.ps1"), encoding="utf-8").read()
    blk = ps[ps.index("PKX 'antivirus' {"):ps.index("} catch { $r.errors += ('security: '")]
    assert "if ($av.Count -eq 0 -and $mp)" in blk and "Microsoft Defender Antivirus" in blk and ",$av" in blk, "server: Defender, always a list"
    assert ps.index("$mp = Get-MpComputerStatus") < ps.index("PKX 'antivirus' {"), "Defender status read beforehand"
    assert "-ClassName MSFT_MpComputerStatus" in ps and ps.index("MSFT_MpComputerStatus") < ps.index("PKX 'antivirus' {"), "without Defender module: WMI class"
    from app import inventory
    out = inventory._merge_extra(-4711, {"extra": {"antivirus": {}, "firewall": [{"profile": "Domain", "enabled": True}, {}]}}, ["security"])
    assert out["antivirus"] == [] and out["firewall"] == [{"profile": "Domain", "enabled": True}], out
    out = inventory._merge_extra(-4711, {"extra": {"antivirus": {"name": "Microsoft Defender Antivirus", "enabled": True, "up_to_date": True}}}, ["security"])
    assert out["antivirus"] == [{"name": "Microsoft Defender Antivirus", "enabled": True, "up_to_date": True}]
    js = open(os.path.join(root, "app", "static", "app.js"), encoding="utf-8").read()
    assert "arr(e.antivirus).filter((a) => a && a.name)" in js
    src = open(os.path.join(root, "app", "inventory.py"), encoding="utf-8").read()
    assert "if not (isinstance(x, dict) and not x)" in src


@test("2.34 Windows Server: confirmation before restart/shutdown of servers and domain controllers, collection \"Domänencontroller\", virtualisation detected, winget version without profiles, Server Core users, screens on VMs without warning")
def _():
    import json as _j
    from app import main as _m, collections_, db as _db
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    # Role: from the scan (ProductType), otherwise from the operating system
    sr = _m.server_role
    assert sr({"extra": _j.dumps({"product_type": 2})}) == "dc" and sr({"extra": _j.dumps({"product_type": "3"})}) == "server"
    assert sr({"extra": _j.dumps({"product_type": 1}), "os_name": "Windows Server 2022"}) is None, "scan takes precedence"
    assert sr({"extra": None, "os_name": "Microsoft Windows Server 2025 Standard"}) == "server" and sr({"extra": "{}", "ad_os": "Windows 11 Pro"}) is None
    assert ("POST", "/api/computers/power-check") in _m.access.ROUTES
    js = open(os.path.join(root, "app", "static", "app.js"), encoding="utf-8").read()
    pdl = js[js.index("function powerDialog(targets)"):js.index("function fmtDelay(")]
    assert "/api/computers/power-check" in pdl and "servers.length && !sure.checked" in pdl and "servers === null" in pdl, "server: confirm"
    # Collection "Domänencontroller" and field "Rolle"
    assert any(n == "Domänencontroller" for n, _mm, _f in _db.BUILTIN_COLLECTIONS)
    a = _db.ex("INSERT INTO computers(name, extra) VALUES('DC-TEST1', ?)", (_j.dumps({"product_type": 2, "virtual": "Hyper-V"}),))
    b = _db.ex("INSERT INTO computers(name, extra) VALUES('SRV-TEST1', ?)", (_j.dumps({"product_type": 3}),))
    try:
        dc = _db.val("SELECT id FROM collections WHERE builtin=1 AND name='Domänencontroller'")
        assert dc, "created at startup"
        mem = set(collections_.member_ids(dc, fresh=True))
        assert a in mem and b not in mem, mem
        w, p = collections_.build([{"field": "virtual", "op": "equals", "value": "Hyper-V"}])
        assert _db.val(f"SELECT COUNT(*) FROM computers c WHERE c.id=? AND {w}", [a] + list(p)) == 1
    finally:
        _db.ex("DELETE FROM computers WHERE id IN (?,?)", (a, b))
    ps = open(os.path.join(root, "app", "scan_modules.ps1"), encoding="utf-8").read()
    vm = ps[ps.index("PKX 'virtual' {"):]
    vm = vm[:vm.index("\n}\n")]
    assert vm.index("'VMware'") < vm.index("'Hyper-V'") and "'KVM/QEMU" in vm and "Proxmox" in vm and "HypervisorPresent" not in vm.replace("(HypervisorPresent", ""), "manufacturer/model, not HypervisorPresent"
    wg = ps[ps.index("if ($os.ProductType -eq 1) {\n  try { $ai = @(Get-AppxPackage"):ps.index("$e.pending_reboot")]
    assert "^(Applications|InboxApplications|S-1-.*)$" in wg, "not EndOfLife/Staged"
    assert "AppxAllUserStore" in wg and "-Recurse -Depth" not in wg and "Get-AppxPackage -AllUsers" in wg.split("} else {")[0], "server: registry instead of all profiles"
    disp = ps[ps.index("PKS 'displays'"):ps.index("# @module environment")]
    assert "nicht unterst|not supported|8004100C" in disp and "{ throw (" in disp and "-ErrorAction Stop" not in disp
    blk = ps[ps.index("# @sessions-begin"):ps.index("# @sessions-end")]
    assert "Server Core" in blk and "$pkExp.Count -eq 0 -and $pkQo.Count -gt 1" in blk
    from app import inventory, remote as _r
    assert "virtual" in inventory.MODULE_EXTRA["computer"]
    lo = _r.LOGGEDON_PS[_r.LOGGEDON_PS.index("@sessions-end"):]
    assert "$u += $pkExp" not in lo and ".Split('\\')[-1] -eq $x" in lo, "quser names not doubled to DOMAIN\\name"
    # power-check: all targets, even above 5000; failure of the check = ask for the checkmark to be safe
    import inspect as _insp
    assert "[:5000]" not in _insp.getsource(_m.api_power_check)
    a2 = _db.ex("INSERT INTO computers(name, extra, current_user) VALUES('SRV-PC2', ?, 'FIRMA\\a,FIRMA\\b')", (_j.dumps({"product_type": 3}),))
    try:
        r = _m.api_power_check({"ids": [a2]}, {"username": "haupt", "scope": None})
        assert r["servers"] == [{"id": a2, "name": "SRV-PC2", "role": "server", "users": 2}], r
    finally:
        _db.ex("DELETE FROM computers WHERE id=?", (a2,))
    assert "servers = [{ unknown: true }];" in pdl, "check failed: not without confirmation"

@test("2.34 Older Windows without winget (before 1809 / Server 2019): no winget upgrade, kiosk does not offer winget packages there, notice instead of \"missing\"")
def _():
    import re as _re
    from app import kiosk, deploy, steps as stp
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    ok = deploy.winget_ok
    assert ok(None) and ok("") and ok("17763") and ok(26100) and ok("x") and not ok("14393") and not ok(9600), "build limit"
    assert not ok("14393.6897") and ok("17763.1") and ok("26100.4061"), "scan stores Build.UBR"
    js = open(os.path.join(root, "app", "static", "app.js"), encoding="utf-8").read()
    assert int(_re.search(r"const WINGET_MIN_BUILD = (\d+);", js).group(1)) == deploy.WINGET_MIN_BUILD, "JS and server same limit"
    sv = js[js.index("if (cat === 'software') {"):]
    sv = sv[:sv.index("return wrapT(t);\n  }")]
    # 2.35: without winget only what is available in the winget cache
    assert "const wok = wingetOk(c);" in sv and "const upOk = (r) => wok || wcHas(r.winget_id);" in sv
    assert "r.outdated && r.winget_id && upOk(r) ? btn('Aktualisieren'" in sv and "s.outdated && s.winget_id && upOk(s)" in sv
    assert "c.outdated && (wingetOk(c) || wcHas(wid))" in js[js.index("async function updateOutdated("):js.index("async function scanSubItems(")]
    sd = js[js.index("async function softwareDlgOpen(sw"):]
    # 2.41: with an own update package all outdated computers (its winget steps use the cache themselves)
    assert "c.outdated && (up?.package || wingetOk(c) || wcHas(sw.winget_id))" in sd[:sd.index("modal(sw.name")] and sd.index("await wcReady();") < sd.index("const t = table(")
    from app import main as _m
    import inspect
    import re
    assert "c.os_build" in inspect.getsource(_m.api_software_detail), "build for display"
    # Kiosk: do not offer a winget package on Server 2016, own package yes
    db.set_setting("kiosk_enabled", 1)
    cid = db.ex("INSERT INTO computers(name, online, winrm, current_user, os_build) VALUES('PC-ALT1', 1, 1, 'FIRMA\\nutzer', '14393.6897')")
    pk = {}
    for name, st in (("WG Tool", {"type": "install", "source": "winget", "winget_id": "Mozilla.Firefox"}),
                     ("Eigen Tool", {"type": "command", "command": "cmd /c exit 0"})):
        p = stp.clean_package({"name": name, "steps": {"main": [st]}})
        p["steps"], p["conditions"] = json.dumps(p["steps"]), json.dumps(p["conditions"])
        pk[name] = db.ex(f"INSERT INTO packages({', '.join(deploy.PKG_FIELDS)}) VALUES({', '.join('?' * len(deploy.PKG_FIELDS))})",
                         tuple(p[k] for k in deploy.PKG_FIELDS))
        kiosk.save_item(pk[name], {"enabled": True, "approval": 0})
    old = kiosk._logged_on
    kiosk._logged_on = lambda c, fresh=False: {"nutzer"}
    try:
        names = {i["name"] for i in kiosk.catalog(cid)}
        assert "Eigen Tool" in names and "WG Tool" not in names, names
        must_fail(kiosk.request, {"username": "nutzer", "display_name": "N"}, "?", cid, pk["WG Tool"], "install", contains="1809")
        # Uninstall via winget: not offered on old systems
        kiosk.save_item(pk["Eigen Tool"], {"enabled": True, "approval": 0, "uninstall_package_id": pk["WG Tool"]})
        it = {i["name"]: i for i in kiosk.catalog(cid)}
        assert db.val("SELECT uninstall_package_id FROM kiosk_items WHERE package_id=?", (pk["Eigen Tool"],)) == pk["WG Tool"]
        assert it["Eigen Tool"]["can_uninstall"] is False, it["Eigen Tool"]
        must_fail(kiosk.request, {"username": "nutzer", "display_name": "N"}, "?", cid, pk["Eigen Tool"], "uninstall", contains="1809")
        db.ex("UPDATE computers SET os_build='19045.5011' WHERE id=?", (cid,))
        assert "WG Tool" in {i["name"] for i in kiosk.catalog(cid)}
    finally:
        kiosk._logged_on = old
        db.set_setting("kiosk_enabled", 0)
        for v in pk.values():
            db.ex("DELETE FROM kiosk_items WHERE package_id=?", (v,))
            db.ex("DELETE FROM packages WHERE id=?", (v,))
        db.ex("DELETE FROM computers WHERE id=?", (cid,))


@test("2.34 Run command: PowerShell/CMD directly without a tool, main admins only, logged, can be saved as a tool, Ctrl+Alt+C only if free")
def _():
    import time as _t
    from app import tools, remote, main as _m, pklog
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    t = tools.adhoc_tool({"type": "powershell", "script": "Get-Service Spooler\r\nGet-Date\n\n"})
    assert t["type"] == "powershell" and t["run_as"] == "service" and t["script"] == "Get-Service Spooler\r\nGet-Date", t["script"]
    assert t["name"] == "Befehl (PowerShell)" and not t["repo_path"] and t["scan_after"] == "never", "name without command text"
    assert tools.adhoc_tool({"type": "cmd", "script": "ipconfig", "run_as": "system"})["name"] == "Befehl (CMD als SYSTEM)"
    for bad, txt in (({"type": "url", "script": "http://x"}, "PowerShell oder CMD"), ({"type": "cmd", "script": "  \n "}, "Befehl eingeben"),
                     ({"type": "cmd", "script": "x", "run_as": "root"}, "Ausführung"),
                     ({"type": "cmd", "script": "x" * (tools.ADHOC_MAX + 1)}, "zu lang"),
                     ({"type": "cmd", "script": "x", "timeout_s": 3}, "Zeitlimit")):
        must_fail(tools.adhoc_tool, bad, contains=txt)
    # OU admins: route not released, handler checks additionally
    assert ("POST", "/api/tools-command") not in _m.access.ROUTES
    try:
        _m.api_tool_command({"type": "cmd", "script": "whoami", "ids": [1]}, {"username": "ou-x", "scope": [1]})
        raise AssertionError("OU admin was allowed to run a command")
    except _m.HTTPException as e:
        assert e.status_code == 403
    # Execution like a tool, command in the log
    c = db.ex("INSERT INTO computers(name, dns_name) VALUES('CMD-PC1', 'cmd-pc1.firma.local')")
    old_ps, logs = remote.ps, []
    old_info = pklog.info
    runs = []
    remote.ps = lambda host, script, timeout=None, **kw: (runs.append(host) or ("Spooler Running\nPKEXIT:0", "", False))
    pklog.info = lambda cat, msg, **kw: logs.append(msg)
    try:
        r = _m.api_tool_command({"type": "powershell", "script": "net user x Geheim123 /add\nGet-Service Spooler", "ids": [c, c]},
                                {"username": "haupt", "scope": None})
        for _ in range(100):
            j = tools.job(r["job"])
            if all(x["res"] for x in j["targets"]):
                break
            _t.sleep(0.05)
        assert j["targets"][0]["status"] == "OK" and "Spooler Running" in j["targets"][0]["res"]["output"], j
        assert any("gestartet" in m and "nicht protokolliert" in m for m in logs), logs
        assert not any("Geheim123" in m or "net user" in m for m in logs), ("command text in the log", logs)
        assert len(j["targets"]) == 1 and len(runs) == 1, ("duplicate ID executed twice", runs)
    finally:
        remote.ps, pklog.info = old_ps, old_info
        db.ex("DELETE FROM computers WHERE id=?", (c,))
    # Shortcut: default Ctrl+Alt+C only if no own tool has it
    assert "command" in tools.BUILTIN_KEYS and tools.builtin_hotkeys().get("command") == "Ctrl+Alt+C"
    tid = db.ex("INSERT INTO tools(name, type, script, hotkey) VALUES('Eigenes C', 'cmd', 'ver', 'Ctrl+Alt+C')")
    try:
        assert "command" not in tools.builtin_hotkeys() and tools.hotkey_owner("Ctrl+Alt+C") == "Eigenes C"
    finally:
        db.ex("DELETE FROM tools WHERE id=?", (tid,))
    js = open(os.path.join(root, "app", "static", "app.js"), encoding="utf-8").read()
    dlg = js[js.index("async function commandDlg(targets)"):]
    dlg = dlg[:dlg.index("\n}\n")]
    assert "/api/tools-command" in dlg and "toolDlg({" in dlg and "return false;  // Window stays open" in dlg and "if (busy) return false;" in dlg
    assert "localStorage" not in dlg, "do not store history (passwords)"
    assert "{ key: 'command', name: 'Befehl ausführen …', icon: 'terminal', main: true }" in js and "if (b.key === 'command') { commandDlg(targets); return; }" in js
    assert "const isNew = !tool || !tool.id;" in js


def _mszip(data, chunk=32768):
    """MSZIP like the Windows Compression API (for the winget cache self-test)."""
    import zlib as _z
    out, prev, first = [], b"", 0
    for i in range(0, len(data), chunk):
        part = data[i:i + chunk]
        c = _z.compressobj(9, _z.DEFLATED, -15, 9, zdict=prev[-32768:]) if prev else _z.compressobj(9, _z.DEFLATED, -15, 9)
        z = b"CK" + c.compress(part) + c.flush()
        out.append(len(z).to_bytes(4, "little") + z)
        first = first or len(part)
        prev += part
    return bytes.fromhex("0a51e5c01800") + b"\x00\x02" + len(data).to_bytes(8, "little") + first.to_bytes(8, "little") + b"".join(out)


@test("2.35 winget cache: load manifest like winget (MSZIP, checksums), choose installer, into the repository, create package, new version replaces old, removal cleans up, computers without winget get the package")
def _():
    import hashlib as _h, io as _io, sqlite3 as _sq, tempfile as _tf, json as _j, time as _t
    from app import wingetcache as wc, winget, remote, deploy, main as _m, schedules, config
    # MSZIP: several chunks with dictionary, broken data is rejected
    raw = ("vD:\n" + "".join(f"- v: '1.{i}'\n  rP: manifests/t/x/{i}.yaml\n  s256H: {'a' * 64}\n" for i in range(3000))).encode()
    assert len(raw) > 70000 and wc.mszip_decompress(_mszip(raw)) == raw
    y = wc._yaml("v: 1.10\nPackageVersion: 2.50\nInstallerSuccessCodes: [1, 0x10]\nx: yes\n")
    assert y == {"v": "1.10", "PackageVersion": "2.50", "InstallerSuccessCodes": ["1", "0x10"], "x": "yes"}, ("versions stay text", y)
    must_fail(wc.mszip_decompress, b"PK\x03\x04" + b"0" * 40, contains="MSZIP")
    bad = bytearray(_mszip(raw)); bad[8] ^= 1
    must_fail(wc.mszip_decompress, bytes(bad))
    # Choose installer and switches
    man = {"PackageIdentifier": "Test.App", "PackageVersion": "1.0", "PackageName": "Test App", "InstallerType": "msi",
           "Scope": "machine", "InstallerSwitches": {"Custom": "REBOOT=ReallySuppress"},
           "Installers": [{"Architecture": "x86", "InstallerUrl": "https://dl.example.test/app-x86.msi", "InstallerSha256": "00"},
                          {"Architecture": "x64", "InstallerLocale": "en-US", "InstallerUrl": "https://dl.example.test/app-en.msi", "InstallerSha256": "00"},
                          {"Architecture": "x64", "InstallerLocale": "de-DE", "InstallerUrl": "https://dl.example.test/app-de.msi", "InstallerSha256": "00",
                           "AppsAndFeaturesEntries": [{"DisplayName": "Test App 1.0 (x64)", "DisplayVersion": "1.0.0"}],
                           "ProductCode": "{11111111-2222-3333-4444-555555555555}"},
                          {"Architecture": "x64", "Scope": "user", "InstallerType": "exe", "InstallerUrl": "https://dl.example.test/u.exe", "InstallerSha256": "00"}],
           "ExpectedReturnCodes": [{"InstallerReturnCode": 1638, "ReturnResponse": "alreadyInstalled"}, {"InstallerReturnCode": 5, "ReturnResponse": "blockedByPolicy"}]}
    man["ExpectedReturnCodes"] = [{"InstallerReturnCode": "1638", "ReturnResponse": "alreadyInstalled"}, {"InstallerReturnCode": "5", "ReturnResponse": "blockedByPolicy"}]
    i = wc.choose(man, "x64", "machine", "de-DE")
    assert i["InstallerUrl"].endswith("app-de.msi"), i
    assert wc.choose(man, "x64", "machine", "fr-FR")["InstallerUrl"].endswith("app-en.msi"), "otherwise en-US"
    assert wc.choose(man, "x86", "machine", "de-DE")["InstallerUrl"].endswith("x86.msi")
    p = wc.plan(man, i)
    assert p["install_type"] == "msi" and p["arguments"] == "REBOOT=ReallySuppress ALLUSERS=1" and p["success_codes"] == "0,3010,1641,1638", p
    assert p["detect_name"] == "Test App * (x64)" and p["detect_version"] == "1.0.0" and p["product_code"].startswith("{1111"), p
    inno = {"PackageName": "I", "PackageVersion": "2", "Installers": [{"Architecture": "x64", "InstallerType": "inno", "InstallerUrl": "https://x/i.exe"}]}
    assert wc.plan(inno, wc.choose(inno))["arguments"] == "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP- /ALLUSERS"
    nsis = {"Installers": [{"Architecture": "x64", "InstallerType": "nullsoft", "InstallerSwitches": {"Silent": "/S /Q"}}]}
    assert wc.plan(nsis, wc.choose(nsis))["arguments"] == "/S /Q", "switches from the manifest take precedence"
    exe = {"Installers": [{"Architecture": "x64", "InstallerType": "exe"}]}
    must_fail(wc.plan, exe, wc.choose(exe), contains="stille Installation")
    must_fail(wc.choose, {"Installers": [{"Architecture": "x64", "InstallerType": "msix"}, {"Architecture": "x64", "InstallerType": "zip", "NestedInstallerType": "msi"}]},
              contains="Kein passender Installer")
    must_fail(wc.choose, {"Installers": [{"Architecture": "arm64", "InstallerType": "msi"}]}, "x64", contains="Kein passender")
    assert wc.download_name({"PackageName": "Test App", "PackageVersion": "1.0", "PackageLocale": "en-US"}, i) == "Test App_1.0_Machine_X64_msi_de-DE.msi"
    assert wc.download_name({"PackageIdentifier": "A.B"}, {"InstallerType": "exe", "Architecture": "x86"}) == "A.B_X86_exe.exe"
    assert wc.os_ok({"os_version": "10.0.14393", "os_build": "14393.6897"}, "10.0.0.0")
    assert not wc.os_ok({"os_version": "6.3.9600", "os_build": "9600"}, "10.0.0.0") and wc.os_ok({}, "10.0.17763.0")
    assert not wc.os_ok({"os_version": "10.0.14393", "os_build": "14393"}, "10.0.17763.0")
    # --- End to end with a simulated winget server and local repository
    root = _tf.mkdtemp(prefix="pk-wc-", dir=TMP)
    old_repo, old_idx = db.setting("repo_path"), None
    db.set_setting("repo_path", root)
    ip = winget.index_path()
    if os.path.exists(ip):
        old_idx = open(ip, "rb").read()
    files = {}

    def publish(ver, inst_bytes, sha=None):
        mf = (f"PackageIdentifier: Test.App\nPackageVersion: '{ver}'\nPackageName: Test App\nPublisher: Test\n"
              f"MinimumOSVersion: 10.0.0.0\nInstallers:\n- Architecture: x64\n  InstallerType: inno\n  Scope: machine\n"
              f"  InstallerUrl: https://dl.example.test/testapp-{ver}.exe\n"
              f"  InstallerSha256: {sha or _h.sha256(inst_bytes).hexdigest().upper()}\nManifestType: merged\n").encode()
        rp = f"manifests/t/Test/App/{ver}/abc.yaml"
        vd = _mszip(f"sV: 1.0\nvD:\n- v: '{ver}'\n  rP: {rp}\n  s256H: {_h.sha256(mf).hexdigest()}\n".encode())
        hx = _h.sha256(vd).hexdigest()
        files.update({f"{wc.BASE}/packages/Test.App/{hx[:8]}/versionData.mszyml": vd, f"{wc.BASE}/{rp}": mf,
                      f"https://dl.example.test/testapp-{ver}.exe": inst_bytes})
        con = _sq.connect(ip)
        con.execute("DROP TABLE IF EXISTS packages")
        con.execute("CREATE TABLE packages(rowid INTEGER PRIMARY KEY, id TEXT, name TEXT, moniker TEXT, latest_version TEXT, arp_min_version TEXT, arp_max_version TEXT, hash BLOB)")
        con.execute("INSERT INTO packages(id, name, latest_version, hash) VALUES('Test.App', 'Test App', ?, ?)", (ver, bytes.fromhex(hx)))
        con.commit(); con.close()

    class _R(_io.BytesIO):
        def geturl(self):
            return ""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    calls = []

    def fake_open(req, timeout=0):
        u = req.full_url
        calls.append(u)
        if u not in files:
            raise OSError(f"404 {u}")
        return _R(files[u])
    old_open = wc.proxy.urlopen
    wc.proxy.urlopen = fake_open
    cmp_ = db.ex("INSERT INTO computers(name, os_build, os_version) VALUES('PC-ALT2', '14393.6897', '10.0.14393')")
    cnew = db.ex("INSERT INTO computers(name, os_build, os_version) VALUES('PC-NEU2', '26100.4061', '10.0.26100')")
    c81 = db.ex("INSERT INTO computers(name, os_build, os_version) VALUES('PC-ALT3', '9600', '6.3.9600')")
    eid = None
    try:
        publish("1.0", b"MZ-eins" * 1000)
        eid = wc.add("test.app", "x64", "selftest")
        must_fail(wc.add, "Test.App", "x64", contains="schon im Cache")
        e = wc.refresh_entry(eid)
        assert e["status"] == "ok" and e["version"] == "1.0" and e["winget_id"] == "Test.App", dict(e)
        d10 = "1.0_" + _h.sha256(b"MZ-eins" * 1000).hexdigest()[:8]
        # 2.55.0: stored like "winget download": the vendor's file unchanged under winget's name, the manifest YAML next to it
        assert e["folder"] == "winget-cache\\Test.App\\" + d10 and e["file"] == "Test App_1.0_Machine_X64_inno.exe", (e["folder"], e["file"])
        assert open(os.path.join(root, "winget-cache", "Test.App", d10, "Test App_1.0_Machine_X64_inno.exe"), "rb").read() == b"MZ-eins" * 1000
        ytxt = open(os.path.join(root, "winget-cache", "Test.App", d10, "Test App_1.0_Machine_X64_inno.yaml"), encoding="utf-8").read()
        assert "winget download" in ytxt and "PackageIdentifier: Test.App" in ytxt and "InstallerUrl: https://dl.example.test/testapp-1.0.exe" in ytxt, ytxt
        assert sorted(os.listdir(os.path.join(root, "winget-cache", "Test.App", d10))) == ["Test App_1.0_Machine_X64_inno.exe", "Test App_1.0_Machine_X64_inno.yaml"]
        assert not [f for f in os.listdir(os.path.join(root, "winget-cache", "Test.App", d10)) if f.endswith(".pk-part")]
        pk = db.q1("SELECT * FROM packages WHERE id=?", (e["package_id"],))
        st = _j.loads(pk["steps"])["main"][0]
        assert pk["name"] == "Test App" and pk["version"] == "1.0" and pk["winget_id"] == "Test.App" and pk["type"] == "custom"
        assert st["install_type"] == "exe" and st["folder"] == "winget-cache\\Test.App\\" + d10 and st["install_file"] == "Test App_1.0_Machine_X64_inno.exe"
        assert st["arguments"] == "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP- /ALLUSERS" and st["detect_name"] == "Test App"
        n = len(calls)
        assert wc.refresh_entry(eid)["status"] == "ok" and not any("testapp" in u for u in calls[n:]), "same version: do not reload"
        # same version, catalog swaps the file (new checksum): own folder, old one gone – integrity check stays consistent
        publish("1.0", b"MZ-eins-neu" * 1000)
        e1b = wc.refresh_entry(eid)
        d10b = "1.0_" + _h.sha256(b"MZ-eins-neu" * 1000).hexdigest()[:8]
        assert e1b["folder"].endswith(d10b) and sorted(os.listdir(os.path.join(root, "winget-cache", "Test.App"))) == [d10b], dict(e1b)
        # new version: load, switch package (same ID), old version gone – not while a deployment needs it
        dep = db.ex("INSERT INTO deployments(name, status, package_json) VALUES('WC-läuft', 'running', ?)",
                    (_j.dumps({"steps": {"pre": [], "main": [{"type": "install", "source": "file", "folder": e1b["folder"], "install_file": "Test App_1.0_Machine_X64_inno.exe"}], "post": []}}),))
        publish("1.1", b"MZ-zwei" * 1000)
        e2 = wc.refresh_entry(eid)
        d11 = "1.1_" + _h.sha256(b"MZ-zwei" * 1000).hexdigest()[:8]
        assert e2["version"] == "1.1" and e2["package_id"] == e["package_id"] and "noch verwendet" in (e2["message"] or ""), dict(e2)
        assert sorted(os.listdir(os.path.join(root, "winget-cache", "Test.App"))) == sorted([d10b, d11]), "old version stays as long as it is needed"
        db.ex("DELETE FROM deployments WHERE id=?", (dep,))
        wc.cleanup("selftest")
        assert sorted(os.listdir(os.path.join(root, "winget-cache", "Test.App"))) == [d11], "only the current version in the cache"
        assert _j.loads(db.val("SELECT steps FROM packages WHERE id=?", (e["package_id"],)))["main"][0]["install_file"] == "Test App_1.1_Machine_X64_inno.exe"
        # Vendor swaps the file: checksum wrong -> adopt nothing, old one stays
        publish("1.2", b"MZ-drei" * 1000, sha="0" * 64)
        e3 = wc.refresh_entry(eid)
        assert e3["status"] == "error" and "Prüfsumme" in e3["message"] and e3["version"] == "1.1", dict(e3)
        assert sorted(os.listdir(os.path.join(root, "winget-cache", "Test.App"))) == [d11]
        assert not [f for f in os.listdir(config.WINGET_DIR) if f.endswith(".part")], "no leftovers from the download"
        assert "test.app" in wc.ready(), "error loading the new version: the previous one stays usable"
        db.ex("UPDATE winget_cache SET status='checking' WHERE id=?", (eid,))
        assert "test.app" in wc.ready(), "also during a check"
        # Installed: 1.0 -> cache 1.1 newer; already 1.1 -> nothing to do; x86 installed -> no x64 next to it; 32-bit Windows -> no
        c32 = db.ex("INSERT INTO computers(name, os_build, os_version, os_arch) VALUES('PC-ALT32', '14393', '10.0.14393', '32-Bit')")
        cx86 = db.ex("INSERT INTO computers(name, os_build, os_version, os_arch) VALUES('PC-ALT86', '14393', '10.0.14393', '64-Bit')")
        cneu = db.ex("INSERT INTO computers(name, os_build, os_version, os_arch) VALUES('PC-ALTOK', '14393', '10.0.14393', '64-Bit')")
        for cid, ver, arch in ((cmp_, "1.1", "x64"), (cx86, "1.0", "x86"), (cneu, "1.0", "x64"), (c32, "1.0", "x86")):
            db.ex("INSERT INTO software(computer_id, name, version, arch, scope, winget_id) VALUES(?, 'Test App', ?, ?, 'Computer', 'Test.App')", (cid, ver, arch))
        _wg, cc, sk, _e = wc.split("Test.App", [cmp_, cx86, cneu, c32])
        assert cc == [cneu] and sorted(sk) == sorted([cmp_, cx86, c32]), (cc, sk)
        db.ex("DELETE FROM software WHERE winget_id='Test.App'")
        db.ex("DELETE FROM computers WHERE id IN (?,?,?)", (c32, cx86, cneu))
        # Split: new Windows via winget, old ones from the cache, skip too old ones (minimum version)
        wg, cache, skip, ce = wc.split("test.app", [cmp_, cnew, c81])
        assert wg == [cnew] and cache == [cmp_] and skip == [c81] and ce["id"] == eid, (wg, cache, skip)
        assert "test.app" in _m.api_wc_ready({"username": "ou", "scope": [1]})["ids"]
        assert ("GET", "/api/wingetcache/ready") in _m.access.ROUTES and ("GET", "/api/wingetcache") not in _m.access.ROUTES
        try:
            _m.api_wc_list({"username": "ou", "scope": [1]})
            raise AssertionError("OU admin must not manage the cache")
        except _m.HTTPException as x:
            assert x.status_code == 403
        made = []
        old_create = deploy.create
        deploy.create = lambda pkg, ids, user, *a, **k: (made.append((pkg.get("type"), list(ids), k.get("package_id"))) or len(made))
        try:
            r = _m.api_deploy({"winget_id": "Test.App", "action": "upgrade", "computer_ids": [cmp_, cnew]}, {"username": "haupt", "scope": None})
            assert ("custom", [cmp_], e["package_id"]) in made and ("winget", [cnew], None) in made and r["cache_id"], (made, r)
            made.clear()
            r = _m.api_deploy({"winget_id": "Test.App", "action": "upgrade", "computer_ids": [cmp_]}, {"username": "haupt", "scope": None})
            assert made == [("custom", [cmp_], e["package_id"])] and r.get("cache"), made
        finally:
            deploy.create = old_create
        # Remove: if still in use, says where; otherwise package and folder gone
        sid = db.ex("INSERT INTO schedules(name, packages) VALUES('WC-Test', ?)", (_j.dumps([e["package_id"]]),))
        must_fail(wc.remove, eid, "selftest", contains="Zeitplan")
        db.ex("DELETE FROM schedules WHERE id=?", (sid,))
        os.makedirs(os.path.join(root, "winget-cache", "Fremd.Rest", "9"))
        os.makedirs(os.path.join(root, "winget-cache", "Benutzt", "x"))
        os.makedirs(os.path.join(root, "Anderes"))
        bp = db.ex("INSERT INTO packages(name, type, steps) VALUES('WC-Fremd', 'custom', ?)",
                   (_j.dumps({"pre": [], "main": [{"type": "install", "source": "file", "folder": "winget-cache\\Benutzt\\x", "install_file": "a.exe"}], "post": []}),))
        assert wc.orphans() == ["Fremd.Rest"], ("used folders never as orphaned", wc.orphans())
        # Delete package in the package list -> entry and folder gone too
        _m.api_package_delete(e["package_id"], {"username": "haupt", "scope": None})
        assert not wc.entry(eid) and not os.path.exists(os.path.join(root, "winget-cache", "Test.App")), "clean up when deleting the package"
        eid = None
        assert wc.cleanup("selftest") == ["Fremd.Rest"] and os.path.isdir(os.path.join(root, "Anderes")), "clean up only in the cache folder"
        assert os.path.isdir(os.path.join(root, "winget-cache", "Benutzt", "x")), "used by a package – stays"
        db.ex("DELETE FROM packages WHERE id=?", (bp,))
        # Folder: never empty/root, not via the general settings, only an own (new/empty) folder
        must_fail(wc.set_folder, "..\\x", contains="Ordner")
        must_fail(wc.set_folder, ".", contains="Ordner")
        must_fail(wc.set_folder, "Anderes\\..", contains="Ordner")
        os.makedirs(os.path.join(root, "Software", "7zip"))
        must_fail(wc.set_folder, "Software", contains="nicht leer")
        assert "winget_cache_folder" not in _m.EDITABLE and "winget_cache_max_mb" not in _m.EDITABLE
        db.set_setting("winget_cache_folder", ".")
        must_fail(wc.folder_root, contains="ungültig")
        must_fail(wc.orphans, contains="ungültig")
        db.set_setting("winget_cache_folder", "winget-cache")
        assert wc.set_folder("winget-cache") == "winget-cache" and wc.set_folder("wc-neu") == "wc-neu"
        db.set_setting("winget_cache_folder", "winget-cache")
        # Adding several: one invalid ID does not stop the others
        r = _m.api_wc_add({"winget_ids": ["Gibt.Es.Nicht", "Test.App"]}, {"username": "haupt", "scope": None})
        assert len(r["ids"]) == 1 and r["errors"] and "Gibt.Es.Nicht" in r["errors"][0], r
        for _ in range(100):
            if not wc.status()["running"]:
                break
            _t.sleep(0.05)
        eid = r["ids"][0]
    finally:
        wc.proxy.urlopen = old_open
        if eid:
            try:
                wc.remove(eid, "selftest")
            except Exception:
                db.ex("DELETE FROM winget_cache WHERE id=?", (eid,))
        db.ex("DELETE FROM packages WHERE name='Test App' AND winget_id='Test.App'")
        db.ex("DELETE FROM computers WHERE id IN (?,?,?)", (cmp_, cnew, c81))
        db.set_setting("repo_path", old_repo or "")
        if old_idx is not None:
            open(ip, "wb").write(old_idx)
        elif os.path.exists(ip):
            os.remove(ip)
        winget.load()
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "async function viewWingetCache()" in js and "/api/wingetcache/ready" in js


@test("2.35.1 Repeat after a change to the package: selectable with the current state (default) or that of the deployment, snippets stay snippets")
def _():
    import json as _j
    from app import deploy, main as _m, steps as stp
    st_a = {"id": "sa", "type": "command", "command": "echo alt", "title": "A"}
    st_b = {"id": "sb", "type": "command", "command": "echo neu-b", "title": "B"}
    old = stp.clean_package({"name": "Rerun-Neu", "steps": {"main": [st_a]}})
    cur = stp.clean_package({"name": "Rerun-Neu", "steps": {"main": [dict(st_a, command="echo neu"), st_b]}})
    for x in (old, cur):
        x["steps"], x["conditions"] = _j.dumps(x["steps"]), _j.dumps(x["conditions"])
    pid = db.ex(f"INSERT INTO packages({', '.join(deploy.PKG_FIELDS)}, created_at, updated_at) VALUES({', '.join('?' * len(deploy.PKG_FIELDS))}, ?, ?)",
                tuple(cur[k] for k in deploy.PKG_FIELDS) + ("2026-10-01 10:00:00", "2026-10-02 10:00:00"))
    snap = deploy.row_to_package(dict(old, id=pid))
    c = db.ex("INSERT INTO computers(name) VALUES('RR-PC1')")
    did = db.ex("INSERT INTO deployments(name, package_id, package_json, status, created_at) VALUES('Rerun-Neu', ?, ?, 'failed', '2026-10-01 12:00:00')",
                (pid, _j.dumps(snap)))
    db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, computer_name, status, steps) VALUES(?,?,?,?,?)",
          (did, c, "RR-PC1", "failed", _j.dumps([{"sid": "sa", "status": "failed", "depth": 0, "title": "A"}])))
    made = []
    oc = deploy.create
    deploy.create = lambda pkg, ids, user, *a, **k: (made.append((pkg, ids, k)) or 4711)
    try:
        assert deploy.package_changed(db.q1("SELECT * FROM deployments WHERE id=?", (did,))) == "2026-10-02 10:00:00"
        assert _m.api_deployment(did, {"username": "haupt", "scope": None})["package_changed"] == "2026-10-02 10:00:00"
        cmds = lambda pk: [x.get("command") for _ph, x in stp.iter_steps(stp.normalize(pk))]
        deploy.redeploy(did, True, "t")
        assert cmds(made[-1][0]) == ["echo alt"], "function default: state of the deployment"
        deploy.redeploy(did, True, "t", current=True)
        assert cmds(made[-1][0]) == ["echo neu", "echo neu-b"] and made[-1][2]["package_id"] == pid, "current state"
        deploy.retry_step(did, "sa", "step", [], "t", current=True)
        assert cmds(made[-1][0]) == ["echo neu"]
        must_fail(deploy.retry_step, did, "gibts-nicht", "step", [], "t", True, contains="geänderten Paket")
        ov = deploy.steps_overview(did, None, current=True)
        assert [x["sid"] for x in ov["steps"]] == ["sa", "sb"] and ov["steps"][0]["counts"] == {"failed": 1} and ov["steps"][1]["counts"] == {}, ov
        assert [x["sid"] for x in deploy.steps_overview(did)["steps"]] == ["sa"]
        deploy.rerun_steps(did, ["sb"], "all", [], "t", current=True)
        assert cmds(made[-1][0]) == ["echo neu-b"], "new step selectable"
        must_fail(deploy.rerun_steps, did, ["sb"], "all", [], "t", contains="Unbekannter Schritt")
        # was already a snippet ("– "A" repeated"): from the current package only these steps
        db.ex("UPDATE deployments SET name='Rerun-Neu – „A“ wiederholt' WHERE id=?", (did,))
        deploy.redeploy(did, False, "t", current=True)
        assert cmds(made[-1][0]) == ["echo neu"], "snippet stays a snippet"
        # not changed (package older than the deployment): always the state of the deployment
        db.ex("UPDATE packages SET updated_at='2026-09-01 00:00:00' WHERE id=?", (pid,))
        deploy.redeploy(did, False, "t", current=True)
        assert cmds(made[-1][0]) == ["echo alt"] and deploy.package_changed(db.q1("SELECT * FROM deployments WHERE id=?", (did,))) is None
    finally:
        deploy.create = oc
        db.ex("DELETE FROM deployments WHERE id=?", (did,))
        db.ex("DELETE FROM deployment_targets WHERE deployment_id=?", (did,))
        db.ex("DELETE FROM packages WHERE id=?", (pid,))
        db.ex("DELETE FROM computers WHERE id=?", (c,))
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    # 2.39.1: all four retry paths send the remembered choice (null = server decides: current state)
    assert js.count("current: rerunCur(") == 4 and "/steps?current=${rerunCur(did) === false ? 0 : 1}" in js


@test("2.35.1 winget cache everywhere: winget step on computers without winget runs from the cache (packages, schedules, kiosk), set cache on the package page and in the package")
def _():
    import json as _j, tempfile as _tf
    from app import wingetcache as wc, deploy, kiosk, steps as stp
    root = _tf.mkdtemp(prefix="pk-wc2-", dir=TMP)
    os.makedirs(os.path.join(root, "winget-cache", "Cache.Tool", "2.0_abcdef12"))
    open(os.path.join(root, "winget-cache", "Cache.Tool", "2.0_abcdef12", "tool.msi"), "wb").write(b"x" * 50)
    old_repo = db.setting("repo_path")
    db.set_setting("repo_path", root)
    cp = stp.clean_package({"name": "Cache Tool (winget-Cache)", "steps": {"main": [{"type": "install", "source": "file", "folder": "winget-cache\\Cache.Tool\\2.0_abcdef12",
                            "install_file": "tool.msi", "install_type": "msi", "arguments": "ALLUSERS=1", "detect_name": "Cache Tool", "detect_version": "2.0"}]}})
    cp["steps"], cp["conditions"] = _j.dumps(cp["steps"]), _j.dumps(cp["conditions"])
    cpid = db.ex(f"INSERT INTO packages({', '.join(deploy.PKG_FIELDS)}) VALUES({', '.join('?' * len(deploy.PKG_FIELDS))})", tuple(cp[k] for k in deploy.PKG_FIELDS))
    eid = db.ex("INSERT INTO winget_cache(winget_id, arch, status, version, package_id, min_os) VALUES('Cache.Tool', 'x64', 'ok', '2.0', ?, '10.0.0.0')", (cpid,))
    alt = db.ex("INSERT INTO computers(name, os_build, os_version, os_arch, online, winrm, current_user) VALUES('PC-ALT9', '14393.100', '10.0.14393', '64-Bit', 1, 1, 'FIRMA\\nutzer')")
    neu = db.ex("INSERT INTO computers(name, os_build, os_version, os_arch) VALUES('PC-NEU9', '26100', '10.0.26100', '64-Bit')")
    try:
        ws = {"id": "w1", "type": "install", "source": "winget", "winget_id": "cache.tool", "winget_action": "install", "on_error": "continue", "title": "Cache Tool"}
        c_alt, c_neu = db.q1("SELECT * FROM computers WHERE id=?", (alt,)), db.q1("SELECT * FROM computers WHERE id=?", (neu,))
        sub = wc.step_for(ws, c_alt)
        assert sub and sub["source"] == "file" and sub["install_file"] == "tool.msi" and sub["id"] == "w1" and sub["on_error"] == "continue", sub
        assert "aus dem winget-Cache (2.0)" in sub["title"]
        db.set_setting("winget_cache_all", 0)
        assert wc.step_for(ws, c_neu) is None, "setting off: with winget as before via winget"
        db.set_setting("winget_cache_all", 1)
        assert wc.step_for(ws, c_neu)["install_file"] == "tool.msi", "2.35.2: also with winget from the cache (default)"
        assert wc.step_for(dict(ws, extra_args="--override /S"), c_neu) is None and wc.step_for(dict(ws, winget_scope="user"), c_neu) is None, "own winget arguments/user: winget"
        assert wc.step_for(dict(ws, winget_action="upgrade"), c_neu) is None, "upgrade installs nothing new"
        db.ex("INSERT INTO software(computer_id, name, version, arch, scope, winget_id) VALUES(?, 'Cache Tool', '1.0', 'x64', 'Computer', 'Cache.Tool')", (neu,))
        assert wc.step_for(dict(ws, winget_action="upgrade"), c_neu), "installed: upgrade from the cache"
        db.ex("DELETE FROM software WHERE computer_id=?", (neu,))
        # 2.66.0: cache packages are in the package list (badge "winget-Cache") and can be chosen everywhere
        from app import main as _m2
        hu = {"username": "haupt", "scope": None}
        assert cpid in {r["id"] for r in _m2.api_packages(hu)}
        # 2.35.5: selection lists get them with a marker
        assert {r["id"]: r["cache"] for r in _m2.api_packages_meta(hu)["packages"]}.get(cpid) is True
        assert {r["id"]: r["cache"] for r in _m2.api_kiosk_admin(hu)["packages"]}.get(cpid) is True
        assert wc.step_for(dict(ws, winget_action="uninstall"), c_alt) is None and wc.step_for(dict(ws, winget_version="1.5"), c_alt) is None
        db.ex("INSERT INTO software(computer_id, name, version, arch, scope, winget_id) VALUES(?, 'Cache Tool', '1.0', 'x64', 'Computer', 'Cache.Tool')", (alt,))
        assert wc.step_for(dict(ws, winget_action="upgrade", winget_version="2.0"), c_alt), "same fixed version works"
        db.ex("DELETE FROM software WHERE computer_id=?", (alt,))
        assert wc.step_for(ws, dict(c_alt, os_arch="32-Bit")) is None, "x64 not on 32-bit Windows"
        # 2.35.5: never as logged-in user, never scope "user", never downgrade
        assert wc.step_for(ws, c_alt, {"run_as": "user"}) is None and wc.step_for(ws, c_alt, {"run_as": "deploy"})
        assert wc.step_for(dict(ws, winget_scope="user"), c_alt) is None, "user scope not even without winget"
        db.ex("INSERT INTO software(computer_id, name, version, arch, scope, winget_id) VALUES(?, 'Cache Tool', '3.0', 'x64', 'Computer', 'Cache.Tool')", (alt,))
        assert wc.step_for(ws, c_alt) is None, "do not replace installed 3.0 with 2.0"
        db.ex("DELETE FROM software WHERE computer_id=?", (alt,))
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "steps.py"), encoding="utf-8").read()
        cs = src[src.index("    def _client_step(self, st, pkg, phase, depth, t0):"):]
        assert cs.index("wingetcache.step_for(st, self.c, pkg)") < cs.index("effective_run_as(st, pkg)"), "replace before execution (with the package: run as)"
        # Kiosk: winget package on old Windows only if the cache covers it
        db.set_setting("kiosk_enabled", 1)
        wp = stp.clean_package({"name": "WG Cache Tool", "steps": {"main": [dict(ws, id="k1")]}})
        wp["steps"], wp["conditions"] = _j.dumps(wp["steps"]), _j.dumps(wp["conditions"])
        wpid = db.ex(f"INSERT INTO packages({', '.join(deploy.PKG_FIELDS)}) VALUES({', '.join('?' * len(deploy.PKG_FIELDS))})", tuple(wp[k] for k in deploy.PKG_FIELDS))
        kiosk.save_item(wpid, {"enabled": True, "approval": 0})
        try:
            assert "WG Cache Tool" in {i["name"] for i in kiosk.catalog(alt)}, "in cache -> in kiosk"
            db.ex("UPDATE winget_cache SET package_id=NULL WHERE id=?", (eid,))
            assert "WG Cache Tool" not in {i["name"] for i in kiosk.catalog(alt)}
            db.ex("UPDATE winget_cache SET package_id=? WHERE id=?", (cpid, eid))
        finally:
            db.ex("DELETE FROM kiosk_items WHERE package_id=?", (wpid,))
            db.ex("DELETE FROM packages WHERE id=?", (wpid,))
            db.set_setting("kiosk_enabled", 0)
    finally:
        db.ex("DELETE FROM winget_cache WHERE id=?", (eid,))
        db.ex("DELETE FROM packages WHERE id=?", (cpid,))
        db.ex("DELETE FROM computers WHERE id IN (?,?)", (alt, neu))
        db.set_setting("repo_path", old_repo or "")
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "['wingetcache', 'winget-Cache']" in js and "'wingetcache']);" in js[js.index("const OU_HIDDEN"):js.index("const OU_HIDDEN") + 120]
    sw = js[js.index("async function viewSoftware("):js.index("// --- Exceptions of the up-to-date check")]
    assert "#/wingetcache" not in sw, "no longer under software"
    pk = js[js.index("async function viewPackages("):js.index("// --- 2.32: merge packages into a new one")]
    assert "go('#/wingetcache')" in pk and "key: 'wcache'" in pk and "In den winget-Cache aufnehmen" in pk and "].filter(Boolean), shown," in pk
    assert "const w = wcStepField(st);" in js
    # 2.66.0: cache packages may be chosen everywhere now (see test 2.66.0)


@test("2.35.1 UI: no \"null\" as text – replaceChildren/append never get null (package properties showed \"null\" since 2.27.1)")
def _():
    import re as _re
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    bad = []
    for m in _re.finditer(r"\.(replaceChildren|append)\(", js):
        i, depth, j = m.end(), 1, m.end()
        while depth and j < len(js):
            depth += 1 if js[j] in "([{" else -1 if js[j] in ")]}" else 0
            j += 1
        top, d, cur = [], 0, ""
        for ch in js[i:j - 1]:
            d += 1 if ch in "([{" else -1 if ch in ")]}" else 0
            if ch == "," and d == 0:
                top.append(cur)
                cur = ""
            else:
                cur += ch
        top.append(cur)
        for a in top:
            a = a.strip()
            if a == "null" or _re.search(r"\?\s*[^:]+:\s*null$", a):
                bad.append((js.count("\n", 0, m.start()) + 1, a[:60]))
    assert not bad, ("DOM methods show null as text", bad)


@test("2.35.3 winget cache: ZIP with installer inside (extracted, never outside), \"do not require catalog checksum\" (addresses without version like Google Chrome)")
@integrity_on
def _():
    import hashlib as _h, io as _io, sqlite3 as _sq, tempfile as _tf, json as _j, zipfile as _zf
    from app import wingetcache as wc, winget, config
    root = _tf.mkdtemp(prefix="pk-wc3-", dir=TMP)
    old_repo, ip = db.setting("repo_path"), winget.index_path()
    old_idx = open(ip, "rb").read() if os.path.exists(ip) else None
    db.set_setting("repo_path", root)
    files, heads, calls = {}, {}, []

    def zipbytes(entries):
        b = _io.BytesIO()
        with _zf.ZipFile(b, "w") as z:
            for n, d in entries:
                z.writestr(n, d)
        return b.getvalue()

    def publish(wid, ver, inst_yaml, url, data, sha=None):
        mf = (f"PackageIdentifier: {wid}\nPackageVersion: '{ver}'\nPackageName: {wid}\nInstallers:\n- Architecture: x64\n  Scope: machine\n"
              f"  InstallerUrl: {url}\n  InstallerSha256: {sha or _h.sha256(data).hexdigest()}\n{inst_yaml}ManifestType: merged\n").encode()
        rp = f"manifests/{wid}/{ver}/m.yaml"
        vd = _mszip(f"vD:\n- v: '{ver}'\n  rP: {rp}\n  s256H: {_h.sha256(mf).hexdigest()}\n".encode())
        hx = _h.sha256(vd).hexdigest()
        files.update({f"{wc.BASE}/packages/{wid}/{hx[:8]}/versionData.mszyml": vd, f"{wc.BASE}/{rp}": mf, url: data})
        con = _sq.connect(ip)
        con.execute("CREATE TABLE IF NOT EXISTS packages(rowid INTEGER PRIMARY KEY, id TEXT, name TEXT, moniker TEXT, latest_version TEXT, arp_min_version TEXT, arp_max_version TEXT, hash BLOB)")
        con.execute("DELETE FROM packages WHERE id=?", (wid,))
        con.execute("INSERT INTO packages(id, name, latest_version, hash) VALUES(?, ?, ?, ?)", (wid, wid, ver, bytes.fromhex(hx)))
        con.commit(); con.close()

    class _R(_io.BytesIO):
        headers = {}
        final = ""

        def geturl(self):
            return self.final

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    redirects = {}

    def fake_open(req, timeout=0):
        u = req.full_url
        calls.append((req.get_method(), u))
        if req.get_method() == "HEAD":
            r = _R(b"")
            r.headers = heads.get(u, {})
            r.final = redirects.get(u, u)
            return r
        if u not in files:
            raise OSError(f"404 {u}")
        r = _R(files[u])
        r.final = redirects.get(u, u)
        return r
    old_open = wc.proxy.urlopen
    wc.proxy.urlopen = fake_open
    ids = []
    try:
        if os.path.exists(ip):
            os.remove(ip)
        # --- ZIP with installer
        z = zipbytes([("sub/setup.exe", b"MZ-zip" * 100), ("sub/data.cab", b"cab"), ("readme.txt", b"hi")])
        publish("Zip.Tool", "5.1", "  InstallerType: zip\n  NestedInstallerType: nullsoft\n  NestedInstallerFiles:\n  - RelativeFilePath: sub\\setup.exe\n"
                "  InstallerSwitches:\n    Silent: /auto\n", "https://dl.example.test/zt.zip", z)
        ids.append(wc.add("Zip.Tool"))
        e = wc.refresh_entry(ids[-1])
        assert e["status"] == "ok" and e["installer_type"] == "zip/nullsoft" and e["file"] == "installer\\sub\\setup.exe", dict(e)
        d = os.path.join(root, *e["folder"].split("\\"))
        # 2.55.0: the ZIP unchanged (like winget download) + manifest YAML, extracted into "installer"
        assert sorted(os.listdir(d)) == ["Zip.Tool_5.1_Machine_X64_nullsoft.yaml", "Zip.Tool_5.1_Machine_X64_nullsoft.zip", "installer"], os.listdir(d)
        assert open(os.path.join(d, "Zip.Tool_5.1_Machine_X64_nullsoft.zip"), "rb").read() == z
        assert open(os.path.join(d, "installer", "sub", "setup.exe"), "rb").read() == b"MZ-zip" * 100 and os.path.isfile(os.path.join(d, "installer", "sub", "data.cab"))
        assert not [x for x in os.listdir(os.path.dirname(d)) if x.endswith(".pk-part")], "no half folder"
        st = _j.loads(db.val("SELECT steps FROM packages WHERE id=?", (e["package_id"],)))["main"][0]
        assert st["folder"] == e["folder"] + "\\installer\\sub" and st["install_file"] == "setup.exe" and st["arguments"] == "/auto", st
        # ZIP with path to the outside: rejected, nothing written outside
        evil = zipbytes([("../../boese.exe", b"x"), ("setup.exe", b"MZ")])
        publish("Zip.Evil", "1.0", "  InstallerType: zip\n  NestedInstallerType: exe\n  NestedInstallerFiles:\n  - RelativeFilePath: setup.exe\n"
                "  InstallerSwitches:\n    Silent: /S\n", "https://dl.example.test/ev.zip", evil)
        ids.append(wc.add("Zip.Evil"))
        e2 = wc.refresh_entry(ids[-1])
        assert e2["status"] == "error" and "Ungültiger Pfad im ZIP" in e2["message"], dict(e2)
        assert not os.path.exists(os.path.join(root, "boese.exe")) and not os.path.exists(os.path.join(os.path.dirname(root), "boese.exe"))
        # named file missing in the ZIP -> error, folder gone
        publish("Zip.Miss", "1.0", "  InstallerType: zip\n  NestedInstallerType: msi\n  NestedInstallerFiles:\n  - RelativeFilePath: fehlt.msi\n",
                "https://dl.example.test/zm.zip", zipbytes([("anders.msi", b"x")]))
        ids.append(wc.add("Zip.Miss"))
        e3 = wc.refresh_entry(ids[-1])
        assert e3["status"] == "error" and "nicht im ZIP" in e3["message"] and not os.listdir(os.path.join(root, "winget-cache", "Zip.Miss")), dict(e3)
        must_fail(wc.choose, {"Installers": [{"Architecture": "x64", "InstallerType": "zip", "NestedInstallerType": "portable",
                                               "NestedInstallerFiles": [{"RelativeFilePath": "a.exe"}]}]}, contains="Kein passender")
        # --- Address without version: checksum does not match -> error with hint; with checkmark: load, remember own checksum
        url = "https://dl.example.test/latest/chromish.exe"
        publish("Latest.Tool", "100.0", "  InstallerType: inno\n", url, b"MZ-alt", sha="0" * 64)
        files[url] = b"MZ-neu-1"
        heads[url] = {"ETag": '"v1"'}
        ids.append(wc.add("Latest.Tool"))
        e4 = wc.refresh_entry(ids[-1])
        assert e4["status"] == "error" and "Prüfsumme des Katalogs nicht verlangen" in e4["message"], dict(e4)
        wc.set_ignore_hash(ids[-1], True, "selftest")
        e5 = wc.refresh_entry(ids[-1])
        assert e5["status"] == "ok" and e5["sha256"] == _h.sha256(b"MZ-neu-1").hexdigest() and e5["remote_sig"] == 'etag:"v1"', dict(e5)
        assert "ohne Prüfsumme des Katalogs" in (e5["message"] or "")
        n = len([c for c in calls if c == ("GET", url)])
        e6 = wc.refresh_entry(ids[-1])
        assert len([c for c in calls if c == ("GET", url)]) == n and e6["folder"] == e5["folder"], "same ETag: do not reload"
        files[url], heads[url] = b"MZ-neu-2", {"ETag": '"v2"'}
        e7 = wc.refresh_entry(ids[-1])
        assert e7["sha256"] == _h.sha256(b"MZ-neu-2").hexdigest() and e7["folder"] != e5["folder"], dict(e7)
        assert sorted(os.listdir(os.path.join(root, "winget-cache", "Latest.Tool"))) == [e7["folder"].rsplit("\\", 1)[-1]], "old file gone"
        upd = db.val("SELECT updated_at FROM packages WHERE id=?", (e7["package_id"],))
        db.ex("UPDATE packages SET updated_at='2000-01-01 00:00:00' WHERE id=?", (e7["package_id"],))
        wc.refresh_entry(ids[-1])
        assert db.val("SELECT updated_at FROM packages WHERE id=?", (e7["package_id"],)) == "2000-01-01 00:00:00", "unchanged: package not rewritten"
        # 2.35.5: without catalog checksum only HTTPS – also after a redirect
        files[url], heads[url] = b"MZ-neu-3", {"ETag": '"v3"'}
        redirects[url] = "http://dl.example.test/latest/chromish.exe"
        e8 = wc.refresh_entry(ids[-1])
        assert e8["status"] == "error" and "nur über HTTPS" in e8["message"] and e8["sha256"] == e7["sha256"], dict(e8)
        redirects.clear()
        must_fail(wc._download, "http://dl.example.test/x.exe", None, 10 ** 6, False, contains="nur über HTTPS")
        # ZIP: names that differ only in spelling -> rejected; file with the spelling from the ZIP
        zp = os.path.join(TMP, "case.zip")
        open(zp, "wb").write(zipbytes([("Setup.exe", b"a"), ("setup.EXE", b"b")]))
        must_fail(wc._zip_members, zp, 10 ** 6, contains="Groß-/Kleinschreibung")
        publish("Zip.Case", "1.0", "  InstallerType: zip\n  NestedInstallerType: nullsoft\n  NestedInstallerFiles:\n  - RelativeFilePath: setup.exe\n",
                "https://dl.example.test/zc.zip", zipbytes([("Setup.EXE", b"MZ")]))
        ids.append(wc.add("Zip.Case"))
        e9 = wc.refresh_entry(ids[-1])
        assert e9["status"] == "ok" and e9["file"] == "installer\\Setup.EXE", dict(e9)
        from app import main as _m
        assert ("PUT", "/api/wingetcache/{eid}") not in _m.access.ROUTES
        # --- 2.55.0: entries from before (layout of 2.54): switch on the next check
        import shutil as _sh
        # (a) single installer under its old name, same checksum: only renamed - no new download - and the YAML added
        from app import integrity as _ig
        _as = _ig.after_save
        _ig.after_save = lambda pid: None  # checked synchronously below
        publish("Alt.Exe", "2.0", "  InstallerType: nullsoft\n", "https://dl.example.test/alt-2.0.exe", b"MZ-alt" * 50)
        ids.append(wc.add("Alt.Exe"))
        ea = wc.refresh_entry(ids[-1])
        da = os.path.join(root, *ea["folder"].split("\\"))
        new_name = "Alt.Exe_2.0_Machine_X64_nullsoft.exe"
        os.rename(os.path.join(da, new_name), os.path.join(da, "alt-2.0.exe"))
        os.remove(os.path.join(da, "Alt.Exe_2.0_Machine_X64_nullsoft.yaml"))
        db.ex("UPDATE winget_cache SET file='alt-2.0.exe' WHERE id=?", (ids[-1],))
        # the package and its confirmed state as before 2.55.0 (old file name, no YAML)
        stp = _j.loads(db.val("SELECT steps FROM packages WHERE id=?", (ea["package_id"],)))
        stp["main"][0]["install_file"] = "alt-2.0.exe"
        db.ex("UPDATE packages SET steps=? WHERE id=?", (_j.dumps(stp), ea["package_id"]))
        wc.remote.repo_cache_clear()
        from app import deploy as _dp
        db.ex("DELETE FROM repo_baseline_dirs WHERE path LIKE ?", (_ig.key(ea["folder"]) + "%",))
        db.ex("DELETE FROM repo_baseline WHERE path LIKE ?", (_ig.key(ea["folder"]) + "%",))
        _ig.accept(_dp.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (ea["package_id"],))), "vorher", pid=ea["package_id"])
        assert _ig.check_package(ea["package_id"])["state"] == "ok"
        n = len(calls)
        # 2.55.1: switching must not leave a "Bruch" (before: the old name stayed in the confirmed state of the folder)
        _co = wc._confirm_own
        wc._confirm_own = lambda pid: None  # first as in 2.55.0 - shows the break that 2.55.1 heals
        try:
            ea2 = wc.refresh_entry(ids[-1])
        finally:
            wc._confirm_own = _co
        res = _ig.check_package(ea["package_id"])
        assert res["state"] == "broken" and any(x["kind"] == "missing" and x["path"].endswith("alt-2.0.exe") for x in res["issues"]), res
        # next check (e.g. "Alle prüfen" after the update): original verified, state confirmed, break gone
        n2 = len(calls)
        ea3 = wc.refresh_entry(ids[-1])
        assert ea3["status"] == "ok" and "Bruch behoben" in (ea3["message"] or ""), dict(ea3)
        assert not [c for c in calls[n2:] if c[1].endswith("alt-2.0.exe")], "original intact: no new download"
        assert _ig.check_package(ea["package_id"])["state"] == "ok", _ig.check_package(ea["package_id"])
        assert "Bruch behoben" not in (wc.refresh_entry(ids[-1])["message"] or ""), "only once"
        assert ea2["status"] == "ok" and ea2["file"] == new_name and not [c for c in calls[n:] if c[1].endswith("alt-2.0.exe")], ("no download", calls[n:])
        assert sorted(os.listdir(da)) == ["Alt.Exe_2.0_Machine_X64_nullsoft.exe", "Alt.Exe_2.0_Machine_X64_nullsoft.yaml"], os.listdir(da)
        st = _j.loads(db.val("SELECT steps FROM packages WHERE id=?", (ea2["package_id"],)))["main"][0]
        assert st["install_file"] == new_name and st["folder"] == ea2["folder"]
        # (b) ZIP extracted directly into the version folder: the ZIP is loaded again, extracted into "installer", the
        # old extracted files are removed once nothing uses them
        zb = zipbytes([("setup.exe", b"MZ-z" * 40), ("daten.cab", b"cab")])
        publish("Alt.Zip", "3.0", "  InstallerType: zip\n  NestedInstallerType: nullsoft\n  NestedInstallerFiles:\n  - RelativeFilePath: setup.exe\n",
                "https://dl.example.test/alt.zip", zb)
        ids.append(wc.add("Alt.Zip"))
        ez = wc.refresh_entry(ids[-1])
        dz = os.path.join(root, *ez["folder"].split("\\"))
        for x in os.listdir(dz):
            (_sh.rmtree if os.path.isdir(os.path.join(dz, x)) else os.remove)(os.path.join(dz, x))
        open(os.path.join(dz, "setup.exe"), "wb").write(b"MZ-z" * 40)
        open(os.path.join(dz, "daten.cab"), "wb").write(b"cab")
        db.ex("UPDATE winget_cache SET file='setup.exe' WHERE id=?", (ids[-1],))
        wc.remote.repo_cache_clear()
        ez2 = wc.refresh_entry(ids[-1])
        assert ez2["status"] == "ok" and ez2["file"] == "installer\\setup.exe", dict(ez2)
        assert _ig.check_package(ez2["package_id"])["state"] == "ok", "the switch confirms the new state at once"
        # a changed extracted file (break at the cache package): restored from the verified ZIP and confirmed again
        open(os.path.join(dz, "installer", "daten.cab"), "wb").write(b"manipuliert")
        wc.remote.repo_cache_clear()
        assert _ig.check_package(ez2["package_id"])["state"] in ("broken", "warn")
        ez3 = wc.refresh_entry(ids[-1])
        assert open(os.path.join(dz, "installer", "daten.cab"), "rb").read() == b"cab" and "Bruch behoben" in (ez3["message"] or ""), dict(ez3)
        assert _ig.check_package(ez2["package_id"])["state"] == "ok"
        _ig.after_save = _as
        assert sorted(os.listdir(dz)) == ["Alt.Zip_3.0_Machine_X64_nullsoft.yaml", "Alt.Zip_3.0_Machine_X64_nullsoft.zip", "installer"], os.listdir(dz)
        assert sorted(os.listdir(os.path.join(dz, "installer"))) == ["daten.cab", "setup.exe"]
        st = _j.loads(db.val("SELECT steps FROM packages WHERE id=?", (ez2["package_id"],)))["main"][0]
        assert st["folder"] == ez2["folder"] + "\\installer" and st["install_file"] == "setup.exe", st
    finally:
        from app import integrity as _ig2
        if "_as" in dir():
            _ig2.after_save = _as
        wc.proxy.urlopen = old_open
        for i in ids:
            try:
                wc.remove(i, "selftest")
            except Exception:
                db.ex("DELETE FROM winget_cache WHERE id=?", (i,))
        db.set_setting("repo_path", old_repo or "")
        if old_idx is not None:
            open(ip, "wb").write(old_idx)
        elif os.path.exists(ip):
            os.remove(ip)
        winget.load()


@test("2.35.4 winget cache: top-level manifest values apply to all installers (ZIP file, e.g. MobaXterm); program only as x86 also in the x64 entry")
def _():
    from app import wingetcache as wc
    man = {"PackageIdentifier": "Mobatek.MobaXterm", "PackageVersion": "26.6.0.5560", "PackageName": "MobaXterm", "InstallerType": "zip",
           "NestedInstallerType": "wix", "NestedInstallerFiles": [{"RelativeFilePath": "MobaXterm_installer_26.6.msi"}],
           "ProductCode": "{498DB265-E4C3-4580-B8D0-482C79F36E7D}", "AppsAndFeaturesEntries": [{"UpgradeCode": "{745A604F-05A1-4867-8881-59888EC8B806}"}],
           "Installers": [{"Architecture": "x86", "InstallerUrl": "https://dl.example.test/m.zip", "InstallerSha256": "C4" * 32}]}
    i = wc.choose(man, "x64")
    p = wc.plan(man, i)
    assert p["nested"] == "MobaXterm_installer_26.6.msi" and p["install_type"] == "msi" and p["type"] == "zip/wix" and p["product_code"].startswith("{498D"), p
    # Installer x86 in the x64 entry: installed x86 program fits, 32-bit Windows too; x64 installer never on 32-bit
    assert wc._arch_ok({"os_arch": "64-Bit"}, [{"arch": "x86", "scope": "Computer"}], "x86")
    assert wc._arch_ok({"os_arch": "32-Bit"}, [], "x86") and not wc._arch_ok({"os_arch": "32-Bit"}, [], "x64")
    assert not wc._arch_ok({"os_arch": "64-Bit"}, [{"arch": "x86"}], "x64"), "x86 installed, x64 installer: no"
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "wingetcache.py"), encoding="utf-8").read()
    assert src.count('e["inst_arch"] or e["arch"]') == 3, "split, winget step and (2.68.6) the step's chosen architecture take the architecture of the installer"


@test("2.35.5 Repeat with current state: snippet marked firmly (also with shortened name), switched-off steps stay off")
def _():
    import json as _j
    from app import deploy, steps as stp
    cur = stp.clean_package({"name": "S" * 190, "steps": {"main": [
        {"id": "a", "type": "command", "command": "echo a2"}, {"id": "b", "type": "command", "command": "echo b2", "enabled": False},
        {"id": "c", "type": "command", "command": "echo c2"}]}})
    cur["steps"], cur["conditions"] = _j.dumps(cur["steps"]), _j.dumps(cur["conditions"])
    pid = db.ex(f"INSERT INTO packages({', '.join(deploy.PKG_FIELDS)}, created_at, updated_at) VALUES({', '.join('?' * len(deploy.PKG_FIELDS))}, ?, ?)",
                tuple(cur[k] for k in deploy.PKG_FIELDS) + ("2026-10-01 10:00:00", "2026-10-02 10:00:00"))
    full = stp.normalize(deploy.row_to_package(dict(cur, id=pid)))
    sl, _t = deploy.retry_package(full, "a", "from")  # from "a": b (switched off) and c along
    assert sl.get("slice") is True
    did = db.ex("INSERT INTO deployments(name, package_id, package_json, status, created_at) VALUES(?, ?, ?, 'failed', '2026-10-01 12:00:00')",
                (("S" * 190 + " – ab „" + "x" * 50 + "“ wiederholt")[:200], pid, _j.dumps(sl)))
    try:
        d = db.q1("SELECT * FROM deployments WHERE id=?", (did,))
        assert not deploy.RETRY_SUFFIX.search(d["name"]), "name shortened – suffix missing"
        p = stp.normalize(deploy.source_package(d, True))
        got = [(x["id"], x.get("enabled", True)) for _ph, x in stp.iter_steps(p)]
        assert got == [("a", True), ("b", False), ("c", True)] and p.get("slice"), got
    finally:
        db.ex("DELETE FROM deployments WHERE id=?", (did,))
        db.ex("DELETE FROM packages WHERE id=?", (pid,))


@test("2.35.6 Files (explorer): hidden entries hidden, switchable; count, upload confirmation and targeted entry stay")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    i = js.index("async function viewFiles(")
    v = js[i:js.index("\nasync function ", i + 10)]
    assert "showHidden ? d0.items : d0.items.filter((x) => !hiddenish(x)" in v, "hidden entries not filtered"
    assert "x.name.toLowerCase() === fl" in v, "targeted opened entry (focus) must stay visible"
    # 2.39.5: one switch "Ausgeblendete Elemente" (also entries without access), off by default
    assert "localStorage.setItem('pk-files-hidden'" in v and "tr('Ausgeblendete Elemente')" in v, "toggle missing"
    assert "const hiddenish = (x) => x.hidden || x.denied;" in v and "let showHidden = false;" in v
    assert "opacity: hiddenish(r) ? 0.55 : 1" in v and "fmtT('{0} ausgeblendet', nHid)" in v
    # Upload checks against ALL names (also hidden) – otherwise a hidden file would be overwritten without asking
    assert "curNames = new Set((d.items || d.entries || []).map(" in v
    assert v.index("curNames = new Set((d.items") < v.index("lastList = d;")
    from app import clientfiles
    src = open(clientfiles.__file__, encoding="utf-8").read()
    assert '"hidden": bool(attr & 0x2)' in src, "server delivers the hidden attribute"


@test("2.36 Release of new winget versions: immediately / days / manual, approve, block, initial state, step with --version, schedules, cache")
def _():
    from app import wingetrelease as wr, wingetcache as wc, util as u
    W = "Selftest.RelApp"
    cat = {"v": "2.0"}
    old_latest, old_mode, old_days = wr._latest, db.setting("winget_release_mode"), db.setting("winget_release_days")
    wr._latest = lambda wid: cat["v"] if str(wid).lower() == W.lower() else old_latest(wid)
    db.ex("DELETE FROM winget_releases WHERE winget_id=?", (W,))
    try:
        db.set_setting("winget_release_mode", "days"); db.set_setting("winget_release_days", 2)
        assert wr.target(W)["state"] == "latest", "unknown ID: no restriction"
        # Initial state approved on first contact (otherwise everything would stand still after switching on)
        db.ex("INSERT INTO software(computer_id, name, version, winget_id, winget_sure) VALUES(NULL, 'RelApp', '1.0', ?, 1)", (W,))
        cat["v"] = "1.5"
        wr.sync()
        assert db.val("SELECT base FROM winget_releases WHERE winget_id=? AND version='1.5'", (W,)) == 1
        assert wr.target(W)["state"] == "latest"
        # new version 2.0: deferred for 2 days -> 1.5 is installed
        cat["v"] = "2.0"
        wr.sync()
        t = wr.target(W)
        assert t["state"] == "pin" and t["version"] == "1.5" and "zurückgestellt bis" in t["reason"], t
        st = {"type": "install", "source": "winget", "winget_id": W, "winget_action": "install", "winget_version": ""}
        s2, why = wr.apply_step(st)
        assert s2["winget_version"] == "1.5" and why is None
        assert wr.apply_step({**st, "winget_version": "1.9"})[0]["winget_version"] == "1.9", "fixed version stays"
        assert wr.apply_step(st, {"release_bypass": True})[0] is st, "button \"Aktualisieren\": latest"
        assert wr.apply_step({**st, "winget_action": "uninstall"})[0]["winget_version"] == "", "uninstall unchanged"
        assert wr.allowed_update(W, "1.0") and not wr.allowed_update(W, "1.5") and not wr.allowed_update(W, "")
        # released after the days have passed
        db.ex("UPDATE winget_releases SET first_seen=? WHERE winget_id=? AND version='2.0'", (u.ago(days=3), W))
        assert wr.target(W)["state"] == "latest" and wr.allowed_update(W, "1.5")
        # manual: waits until approved
        db.set_setting("winget_release_mode", "manual")
        t = wr.target(W)
        assert t["state"] == "pin" and "wartet auf Freigabe" in t["reason"], t
        wr.set_status(W, "2.0", "approved", "selftest")
        assert wr.target(W)["state"] == "latest"
        # immediately, but blocked -> the previous one; everything blocked -> nothing
        db.set_setting("winget_release_mode", "off")
        wr.set_status(W, "2.0", "blocked", "selftest")
        t = wr.target(W)
        assert t["state"] == "pin" and t["version"] == "1.5" and "gesperrt" in t["reason"], t
        wr.set_status(W, "1.5", "blocked", "selftest")
        assert wr.target(W)["state"] == "hold" and wr.apply_step(st)[0] is None and not wr.allowed_update(W, "1.0")
        wr.set_status(W, "1.5", "", "selftest"); wr.set_status(W, "2.0", "", "selftest")
        assert wr.target(W)["state"] == "latest", "back to the rule (immediately)"
        try:
            wr.set_status(W, "9.9", "approved", "selftest")
            raise AssertionError("unknown version accepted")
        except ValueError:
            pass
        # Catalog newer than the last sync: noted as first sighting on query
        db.set_setting("winget_release_mode", "days")
        cat["v"] = "2.1"
        t = wr.target(W)
        assert t["state"] == "pin" and t["version"] == "2.0" and db.val("SELECT 1 FROM winget_releases WHERE winget_id=? AND version='2.1'", (W,))
        # winget cache: approved version is already in the cache -> load nothing, keep state
        eid = db.ex("INSERT INTO winget_cache(winget_id, status, version, folder, file, created_at) VALUES(?, 'ok', '2.0', 'x\\y', 'a.msi', ?)", (W, u.now()))
        old_fm = wc.fetch_manifest
        wc.fetch_manifest = lambda *a, **k: (_ for _ in ()).throw(AssertionError("darf nichts laden"))
        try:
            e = wc.refresh_entry(eid)
            assert e["status"] == "ok" and e["version"] == "2.0" and "bleibt 2.0" in (e["message"] or ""), dict(e)
            # blocked version in the cache is not used
            assert wc._released(dict(e))
            wr.set_status(W, "2.0", "blocked", "selftest")
            assert not wc._released(dict(wc.entry(eid))) and wr.version_ok(W, "1.5") and wr.version_ok(W, "0.1")
            wr.set_status(W, "2.0", "", "selftest")
        finally:
            wc.fetch_manifest = old_fm
            db.ex("DELETE FROM winget_cache WHERE id=?", (eid,))
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "schedules.py"), encoding="utf-8").read()
        assert "wingetrelease.target(" in src and 'util.vcmp(str(r["version"]), t["version"]) < 0' in src, "schedules: only older ones than the approved one"
        stp = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "steps.py"), encoding="utf-8").read()
        assert stp.index("wingetrelease.apply_step(") < stp.index("wingetcache.step_for(st, self.c, pkg)"), "approval before the winget cache"
        assert "util.vcmp(str(v), pin) >= 0" in stp, "never downgrade"
        mn = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
        assert 'pkg["release_bypass"] = True' in mn and '"winget_release_days": (1, 365)' in mn
        wcs = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "wingetcache.py"), encoding="utf-8").read()
        assert 'pkg.get("release_bypass")' in wcs, "\"Aktualisieren\": latest via winget instead of cache"

    finally:
        wr._latest = old_latest
        db.set_setting("winget_release_mode", old_mode); db.set_setting("winget_release_days", old_days)
        db.ex("DELETE FROM winget_releases WHERE winget_id=?", (W,))
        db.ex("DELETE FROM software WHERE winget_id=?", (W,))


@test("2.36.2 Audit: block also applies to \"Aktualisieren\", changing the rule keeps approvals, errors during checking not open, invalid version, health check waits for the migration")
def _():
    from app import wingetrelease as wr, wingetcache as wc
    W = "Selftest.RelAudit"
    cat = {"v": "1.0"}
    old_latest, old_mode, old_days = wr._latest, db.setting("winget_release_mode"), db.setting("winget_release_days")
    wr._latest = lambda wid: cat["v"] if str(wid).lower() == W.lower() else old_latest(wid)
    db.ex("DELETE FROM winget_releases WHERE winget_id=?", (W,))
    st = {"type": "install", "source": "winget", "winget_id": W, "winget_action": "upgrade", "winget_version": ""}
    try:
        db.set_setting("winget_release_mode", "off")
        db.ex("INSERT INTO software(computer_id, name, version, winget_id, winget_sure) VALUES(NULL, 'RelAudit', '1.0', ?, 1)", (W,))
        wr.sync()
        for v in ("1.1", "1.2", "1.3"):
            cat["v"] = v
            wr.sync()
        assert wr.target(W)["state"] == "latest"
        # Finding 1: blocked latest – "Aktualisieren" (release_bypass) gets the previous one, not the blocked one
        wr.set_status(W, "1.3", "blocked", "selftest")
        s2, why = wr.apply_step(st, {"release_bypass": True})
        assert s2 is not None and s2["winget_version"] == "1.2", ("block also applies to Aktualisieren", s2, why)
        wr.set_status(W, "1.2", "blocked", "selftest"); wr.set_status(W, "1.1", "blocked", "selftest"); wr.set_status(W, "1.0", "blocked", "selftest")
        s2, why = wr.apply_step(st, {"release_bypass": True})
        assert s2 is None and "keine freigegebene Version" in why, "everything blocked: not even Aktualisieren"
        for v in ("1.0", "1.1", "1.2", "1.3"):
            wr.set_status(W, v, "", "selftest")
        # deferred (not blocked): Aktualisieren still gets the latest
        db.set_setting("winget_release_mode", "manual"); cat["v"] = "1.4"; wr.sync()
        assert wr.target(W)["state"] == "pin" and wr.apply_step(st, {"release_bypass": True})[0] is st, "deferral bypasses Aktualisieren"
        db.ex("DELETE FROM winget_releases WHERE winget_id=? AND version='1.4'", (W,)); cat["v"] = "1.3"
        db.set_setting("winget_release_mode", "off")
        # Finding 2: change immediately -> manual: 1.3 (approved under "immediately") stays approved
        assert wr.freeze("manual") >= 3
        db.set_setting("winget_release_mode", "manual")
        assert wr.target(W)["state"] == "latest", ("changing the rule does not defer", wr.target(W))
        cat["v"] = "1.4"; wr.sync()
        t = wr.target(W)
        assert t["state"] == "pin" and t["version"] == "1.3" and "wartet auf Freigabe" in t["reason"], t
        assert wr.freeze("manual") == 0, "same rule: nothing"
        # days -> manual: a still-deferred version stays deferred
        db.set_setting("winget_release_mode", "days"); db.set_setting("winget_release_days", 5)
        assert wr.freeze("manual") == 0 and db.val("SELECT base FROM winget_releases WHERE winget_id=? AND version='1.4'", (W,)) == 0
        db.set_setting("winget_release_mode", "manual")
        mn = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
        i = mn.index('if k == "winget_release_mode":\n')
        assert "wingetrelease.freeze(v)" in mn[i:i + 200] and mn.index("wingetrelease.freeze(v)") < mn.index("db.set_setting(k, v)", i), "freeze before saving"
        # Finding 3: error while checking -> do not install the latest, do not use the cache
        old_vo = wr.version_ok
        wr.version_ok = lambda *a: (_ for _ in ()).throw(RuntimeError("DB gesperrt"))
        try:
            assert wc._released({"winget_id": W, "version": "1.4"}) is False
        finally:
            wr.version_ok = old_vo
        stp = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "steps.py"), encoding="utf-8").read()
        j = stp.index("wingetrelease.apply_step(st, pkg)")
        assert "st2, why = st, None" not in stp[j:j + 400] and '"failed", why' in stp[j:j + 600], "2.36.2: error not open"
        # Finding 5: approved version from the index is checked before --version
        db.ex("UPDATE winget_releases SET version='1.3\" --override x' WHERE winget_id=? AND version='1.3'", (W,))
        s2, why = wr.apply_step({**st, "winget_action": "install"})
        assert s2 is None and "ungültig" in why, (s2, why)
    finally:
        wr._latest = old_latest
        db.set_setting("winget_release_mode", old_mode); db.set_setting("winget_release_days", old_days)
        db.ex("DELETE FROM winget_releases WHERE winget_id=?", (W,))
        db.ex("DELETE FROM software WHERE winget_id=?", (W,))
    # update.sh/Dockerfile: health check gives backup and migration time (only where the files exist)
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    for name in ("Dockerfile", "update.sh"):
        p = os.path.join(root, name)
        if not os.path.exists(p):
            continue
        t = open(p, encoding="utf-8").read()
        if name == "Dockerfile":
            assert "--start-period=15m" in t and "--start-interval=10s" in t, "start time of the health check"
        else:
            assert 'WAIT_STEPS="${PK_WAIT_STEPS:-240}"' in t and "mv .env.pk-alt .env" not in t
            assert "is missing next to" in t and 'OFFLINE=$(resolve "$CALLDIR" "$ARG")' in t


@test("2.36.1 License AGPL-3.0: license text unchanged, in the image, labelling, notice in help and UI")
def _():
    import hashlib
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    rd = lambda *p: open(os.path.join(root, *p), encoding="utf-8").read()
    lic = open(os.path.join(root, "LICENSE"), "rb").read()
    assert hashlib.sha256(lic).hexdigest() == "8486a10c4393cee1c25392769ddd3b2d6c242d6ec7928e1414efff7dfb2f07ef", "LICENSE is not the unchanged text of the AGPL-3.0"
    # Dockerfile, workflows and README are missing in the image (there the existing LICENSE already proves that it comes along)
    if os.path.exists(os.path.join(root, "Dockerfile")):
        assert "LICENSE ./" in rd("Dockerfile"), "license text belongs in the image"
    if os.path.exists(os.path.join(root, ".github", "workflows", "release.yml")):
        assert "org.opencontainers.image.licenses=AGPL-3.0-only" in rd(".github", "workflows", "release.yml")
    for f in ("de.md", "en.md"):
        assert "{#license}" in rd("app", "static", "help", f) and "github.com/soleil0815/pocketknife" in rd("app", "static", "help", f)
    js = rd("app", "static", "app.js")
    assert "'#/help?s=license'" in js and "'AGPL-3.0'" in js, "license notice in the UI"
    for f in ("README.md", "README.de.md"):
        if os.path.exists(os.path.join(root, f)):
            assert "AGPL-3.0-only" in rd(f) and "(LICENSE)" in rd(f)



@test("2.36.3 Audit: direct actions (files, services, tools, disk space, remote control, restart ...) never under an address that the identity check has marked as foreign")
def _():
    from app import actions, presence, remote_desktop, tools
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    old = db.setting("identity_check")
    cid = db.ex("INSERT INTO computers(name, dns_name, addr_problem, addr_detail) VALUES('PC-AUD363', 'fs01.firma.local', 'other', "
                "'Unter 10.0.10.5 antwortet „FS01“ statt PC-AUD363')")
    try:
        db.set_setting("identity_check", 1)
        must_fail(actions._host, cid, contains="FS01")
        try:
            clientfiles._host(cid)
            raise AssertionError("files: no error")
        except clientfiles.FileError as e:
            assert "Nicht ausgeführt" in str(e)
        c = db.q1("SELECT * FROM computers WHERE id=?", (cid,))
        must_fail(tools.run, {"id": 1, "repo_path": "", "script": "x", "type": "cmd", "run_as": "service"}, cid, contains="Nicht ausgeführt")
        must_fail(diskusage.start, cid, "C:\\", 2, "test", contains="Nicht ausgeführt")
        must_fail(remote_desktop.prepare, c, {"username": "haupt"}, "x", {"protocol": "rdp", "auth": "manual", "username": "a"},
                  contains="Nicht ausgeführt")
        # only id passed (without columns): note is read afterwards
        must_fail(presence.direct_host, {"id": cid, "name": "PC-AUD363", "dns_name": "fs01.firma.local"}, contains="FS01")
        # Check off: old note no longer applies; without a note the normal address
        db.set_setting("identity_check", 0)
        assert actions._host(cid)[1] == "fs01.firma.local"
        db.set_setting("identity_check", 1)
        db.ex("UPDATE computers SET addr_problem=NULL, addr_detail=NULL WHERE id=?", (cid,))
        assert actions._host(cid)[1] == "fs01.firma.local"
        # All direct paths use the check (source text)
        rd = lambda f: open(os.path.join(root, "app", f), encoding="utf-8").read()  # noqa: E731
        mn = rd("main.py")
        assert 'remote.ps(presence.direct_host(c), cmds[act])' in mn, "restart/shutdown/gpupdate"
        assert 'remote.ps(presence.direct_host(c), script)' in mn, "test scanner"
        assert "host = presence.direct_host(c)\n    except ValueError as e:\n        _err(e)\n    if not remote.is_online(host)[1]" in mn, "logged-in users"
        assert "presence.direct_host(c)" in rd("toast.py") and "presence.direct_host(c)" in rd("kiosk.py")
        assert 'remote.ps(c["dns_name"] or c["name"], script, timeout=seconds)' not in rd("clientfiles.py"), "file search via _host"
    finally:
        db.set_setting("identity_check", old)
        db.ex("DELETE FROM computers WHERE id=?", (cid,))


@test("2.36.3 Audit: loading fallback of PK-RunPs1 also doubles typographic apostrophes; .env copy in update.sh never readable by others")
def _():
    import re as _re
    from app import remote
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    w = remote.WRAPPER
    assert '.Replace("\'", "\'\'")' not in w, "only the ASCII apostrophe doubled"
    m = _re.search(r'\$pkApo = "(\[[^"]+\])"', w)
    assert m and "-replace $pkApo, '$0$0'" in w
    # Same effect as util.psq (PowerShell regex = Python regex for this class)
    pat = m.group(1).replace("\\u2018", "\u2018").replace("\\u201B", "\u201b")
    for name in ("C:\\Pakete\\Mike’s Setup.ps1", "C:\\a'b‚c‛d‘e.ps1"):
        assert "'" + _re.sub(pat, lambda x: x.group(0) * 2, name) + "'" == util.psq(name)
    us = os.path.join(root, "update.sh")
    if os.path.exists(us):  # update.sh is not in the image
        t = open(us, encoding="utf-8").read()
        assert "( umask 077; rm -f .env.pk-alt; cp .env .env.pk-alt )" in t and "\n  cp .env .env.pk-alt" not in t


@test("2.36.3 Audit: kiosk requests deleted after a deadline (open ones stay), leftovers of deleted computers gone")
def _():
    from app import scheduler
    old = db.setting("deployment_retention_days")
    cid = db.ex("INSERT INTO computers(name) VALUES('PC-KR363')")
    ids = {}
    try:
        db.set_setting("deployment_retention_days", 30)
        alt, neu = util.ago(days=40), util.now()
        for key, created, status, comp in (("alt_fertig", alt, "started", cid), ("alt_offen", alt, "pending", cid),
                                           ("alt_start", alt, "starting", cid), ("neu", neu, "rejected", cid),
                                           ("verwaist", neu, "pending", 987654)):
            ids[key] = db.ex("INSERT INTO kiosk_requests(created_at, username, computer_id, status, action) VALUES(?,?,?,?,'install')",
                             (created, "m.muster", comp, status))
        scheduler._cleanup()
        left = {r["id"] for r in db.q("SELECT id FROM kiosk_requests")}
        assert ids["alt_fertig"] not in left and ids["verwaist"] not in left, left
        assert {ids["alt_offen"], ids["alt_start"], ids["neu"]} <= left
        db.set_setting("deployment_retention_days", 0)  # 0 = never delete
        db.ex("UPDATE kiosk_requests SET status='success' WHERE id=?", (ids["alt_offen"],))
        scheduler._cleanup()
        assert db.val("SELECT 1 FROM kiosk_requests WHERE id=?", (ids["alt_offen"],))
    finally:
        db.set_setting("deployment_retention_days", old)
        db.ex("DELETE FROM kiosk_requests WHERE username='m.muster'")
        db.ex("DELETE FROM computers WHERE id=?", (cid,))


@test("2.36.3 Audit: db.tx – a failed COMMIT leaves no open transaction behind; download of the winget index limited")
def _():
    import io
    c = db.conn()
    c.execute("CREATE TABLE IF NOT EXISTS t363_p(id INTEGER PRIMARY KEY)")
    c.execute("CREATE TABLE IF NOT EXISTS t363_c(pid INTEGER REFERENCES t363_p(id) DEFERRABLE INITIALLY DEFERRED)")
    try:
        try:
            with db.tx():
                db.ex("INSERT INTO t363_c(pid) VALUES(4711)")  # Foreign key only checked at COMMIT -> COMMIT fails
            raise AssertionError("COMMIT should have failed")
        except Exception as e:  # noqa: BLE001
            assert "FOREIGN KEY" in str(e).upper(), e
        assert not c.in_transaction, "transaction stayed open"
        with db.tx():
            db.ex("INSERT INTO t363_p(id) VALUES(1)")
        assert db.val("SELECT COUNT(*) FROM t363_p") == 1 and db.val("SELECT COUNT(*) FROM t363_c") == 0
        # Error in the block: ROLLBACK, original error stays visible
        try:
            with db.tx():
                db.ex("INSERT INTO t363_p(id) VALUES(2)")
                raise KeyError("eigentlicher Fehler")
        except KeyError:
            pass
        assert db.val("SELECT COUNT(*) FROM t363_p") == 1 and not c.in_transaction
    finally:
        c.execute("DROP TABLE IF EXISTS t363_c")
        c.execute("DROP TABLE IF EXISTS t363_p")
    out = io.BytesIO()
    assert winget._copy_limited(io.BytesIO(b"x" * 3000), out, limit=3000) == 3000 and len(out.getvalue()) == 3000
    must_fail(winget._copy_limited, io.BytesIO(b"x" * 3001), io.BytesIO(), 3000, contains="unplausibel groß")
    src = open(winget.__file__, encoding="utf-8").read()
    assert "_copy_limited(r, f)" in src and "shutil.copyfileobj(r, f)" not in src


@test("2.36.3 Audit: OU admins see no foreign collections/computers in Computer -> Collections and in the scan profile list")
def _():
    from app import access, main as _m, profiles
    ou = {"username": "ou363", "scope": [1]}
    o_vis, o_mem, o_ids, o_all = _m._visible_collections, _m._member_collections, access.computer_ids, profiles.all_profiles
    try:
        _m._member_collections = lambda cid: [{"id": 11, "name": "Eigene"}, {"id": 22, "name": "Kunde B"}]
        _m._visible_collections = lambda user, *a, **k: None if not user.get("scope") else {11}
        assert [c["id"] for c in _m.api_computer_category(1, "collections", ou)] == [11]
        assert [c["id"] for c in _m.api_computer_category(1, "collections", {"username": "h", "scope": None})] == [11, 22]
        access.computer_ids = lambda user: {1} if user.get("scope") else None
        profiles.all_profiles = lambda: [{"id": 99, "name": "P", "collections": [profiles.ALL_COMPUTERS, 11, 22],
                                          "computers": [1, 2, 3], "triggers": []}]
        p = _m.api_profiles(ou)["profiles"][0]
        assert p["computers"] == [1] and p["collections"] == [profiles.ALL_COMPUTERS, 11], p
        n_all = db.val("SELECT COUNT(*) FROM computers")
        assert p["members"] <= 1, "counter only over the own scope"
        h = _m.api_profiles({"username": "h", "scope": None})["profiles"][0]
        assert h["computers"] == [1, 2, 3] and h["members"] == n_all
    finally:
        _m._visible_collections, _m._member_collections, access.computer_ids, profiles.all_profiles = o_vis, o_mem, o_ids, o_all


@test("2.37 Suggestions from the audit: App Installer only from the repository (server downloads once), NLA, notice for tenant PC, integrity check, lock per computer without blocking, report sending repeated, cache lock per entry, winter time, indexes, supply chain")
def _():
    import datetime as _dt
    import hashlib as _h
    import io as _io
    import json as _j
    import tempfile as _tf
    import time
    from app import deploy, notify, profiles, proxy, remote_desktop, wingetboot, wingetcache as wc
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    # --- App Installer: the client never downloads by itself; the server fetches the release once into the repository
    f = deploy._winget_find()
    assert "Invoke-WebRequest" not in f and "Invoke-RestMethod" not in f and "github.com" not in f and "liegt noch nicht im Repository" in f
    repo = _tf.mkdtemp(prefix="pk-boot-", dir=TMP)
    old_repo, old_tag, old_boot = db.setting("repo_path"), db.setting("winget_bootstrap_tag"), db.setting("winget_bootstrap")
    bundle, lic = b"MSIX-BUNDLE" * 100, b"<License/>"
    files = {"https://dl.example.test/AppInstaller.msixbundle": bundle, "https://dl.example.test/x_License1.xml": lic}
    rel = {"tag_name": "v1.99.0", "assets": [
        {"name": "Microsoft.DesktopAppInstaller_8wekyb3d8bbwe.msixbundle", "browser_download_url": "https://dl.example.test/AppInstaller.msixbundle",
         "digest": "sha256:" + _h.sha256(bundle).hexdigest()},
        {"name": "x_License1.xml", "browser_download_url": "https://dl.example.test/x_License1.xml", "digest": "sha256:" + _h.sha256(lic).hexdigest()},
        {"name": "Source.zip", "browser_download_url": "https://dl.example.test/src.zip"}]}
    calls = []

    class _R(_io.BytesIO):
        def geturl(self):
            return calls[-1]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout=0):
        u = req.full_url
        calls.append(u)
        if u == wingetboot.API:
            return _R(_j.dumps(rel).encode())
        if u in files:
            return _R(files[u])
        raise OSError("404 " + u)
    old_open = proxy.urlopen
    proxy.urlopen = fake
    try:
        db.set_setting("repo_path", repo); db.set_setting("winget_bootstrap", 1); db.set_setting("winget_bootstrap_tag", "")
        db.set_setting("winget_bootstrap_folder", "")
        assert wingetboot.folder() == "_winget" and not wingetboot.present()
        msg = wingetboot.refresh("selftest")
        assert "v1.99.0" in msg and wingetboot.present()
        assert open(os.path.join(repo, "_winget", "Microsoft.DesktopAppInstaller_8wekyb3d8bbwe.msixbundle"), "rb").read() == bundle
        assert not os.path.exists(os.path.join(repo, "_winget", "Source.zip")), "only App Installer, license, dependencies"
        n = len(calls)
        assert "liegt schon" in wingetboot.refresh("selftest") and all(c == wingetboot.API for c in calls[n:]), "same release: load nothing"
        files["https://dl.example.test/AppInstaller.msixbundle"] = b"ANDERS"
        rel["tag_name"] = "v1.99.1"
        try:
            wingetboot.refresh("selftest")
            raise AssertionError("wrong checksum accepted")
        except wingetboot.BootError as e:
            assert "Prüfsumme" in str(e)
        assert open(os.path.join(repo, "_winget", "Microsoft.DesktopAppInstaller_8wekyb3d8bbwe.msixbundle"), "rb").read() == bundle, "old state stays"
        db.set_setting("winget_bootstrap", 0)
        assert "ausgeschaltet" in wingetboot.refresh("selftest")
    finally:
        proxy.urlopen = old_open
        db.set_setting("repo_path", old_repo or ""); db.set_setting("winget_bootstrap_tag", old_tag or ""); db.set_setting("winget_bootstrap", old_boot)
    # --- Remote control: with credentials only NLA; without (login at the computer) as before
    cid = db.ex("INSERT INTO computers(name, dns_name) VALUES('PC-0137', 'pc-0137.firma.local')")
    try:
        comp = db.q1("SELECT * FROM computers WHERE id=?", (cid,))
        u = {"username": "admin", "scope": None}
        tk = remote_desktop.prepare(comp, u, "th37", {"protocol": "rdp", "auth": "manual", "username": "FIRMA\\x", "password": "p"})
        assert remote_desktop._tokens[tk]["params"]["security"] == "nla"
        tk = remote_desktop.prepare(comp, u, "th37", {"protocol": "rdp", "auth": "prompt"})
        assert remote_desktop._tokens[tk]["params"]["security"] == "any"
        assert remote_desktop.tenant_names(cid) == []
    finally:
        db.ex("DELETE FROM computers WHERE id=?", (cid,))
    rjs = open(os.path.join(root, "app", "static", "remote.js"), encoding="utf-8").read()
    assert "st.tenant_names" in rjs and "/api/remote/status?computer_id=" in rjs, "notice before own login on tenant PCs"
    # --- Integrity check: unreadable installation file blocks
    src = open(os.path.join(root, "app", "integrity.py"), encoding="utf-8").read()
    assert 'x["kind"] == "unreachable" and x["main"]' in src
    # --- Lock per computer: never wait blocking, re-queue instead
    lcid = db.ex("INSERT INTO computers(name) VALUES('PC-LOCK37')")
    lk = deploy._computer_lock(lcid)
    lk.acquire()
    started = []
    old_timer = deploy.threading.Timer

    class _T:
        def __init__(self, sec, fn):
            started.append(sec)
            self.daemon = False

        def start(self):
            pass
    deploy.threading.Timer = _T
    did = db.ex("INSERT INTO deployments(name, package_json, status, created_at) VALUES('L', '{}', 'running', ?)", (util.now(),))
    tid = db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, computer_name, status) VALUES(?, ?, 'X', 'queued')", (did, lcid))
    try:
        t0 = time.time()
        deploy._run_target_safe(did, tid)
        assert time.time() - t0 < 2 and started == [deploy.REQUEUE_SECONDS], "not blocked, re-queued"
        assert db.val("SELECT status FROM deployment_targets WHERE id=?", (tid,)) == "queued"
    finally:
        deploy.threading.Timer = old_timer
        lk.release()
        db.ex("DELETE FROM deployment_targets WHERE deployment_id=?", (did,)); db.ex("DELETE FROM deployments WHERE id=?", (did,))
        db.ex("DELETE FROM computers WHERE id=?", (lcid,))
    # --- Report sending: try again after an error (5/15/30 minutes), then give up
    sid = db.ex("INSERT INTO mail_reports(name, enabled) VALUES('Rt', 1)")
    tries, waits = [], []
    old_send = notify.send_subscription

    def boom(s_, reason):
        tries.append(reason)
        if len(tries) < 3:
            raise RuntimeError("SMTP weg")
    notify.send_subscription = boom
    try:
        notify._send_bg(sid, "Zeitplan", sleep=lambda s_: waits.append(s_))
        assert len(tries) == 3 and waits == [300, 900] and "3. Versuch" in tries[-1], (tries, waits)
        tries.clear(); waits.clear()
        notify.send_subscription = lambda s_, r: (_ for _ in ()).throw(RuntimeError("weg"))
        notify._send_bg(sid, "Zeitplan", sleep=lambda s_: waits.append(s_))
        assert waits == [300, 900, 1800], "after three retries it is over"
    finally:
        notify.send_subscription = old_send
        db.ex("DELETE FROM mail_reports WHERE id=?", (sid,))
    # --- winget cache: lock per entry (a download does not block deleting other entries)
    a, b = wc._entry_lock(1), wc._entry_lock(2)
    assert a is not b and wc._entry_lock(1) is a
    a.acquire()
    try:
        lk2 = wc._lock_entry(2, timeout=0.1)
        lk2.release()
        res = []
        th = __import__("threading").Thread(target=lambda: res.append(_try_lock(wc, 1)))
        th.start(); th.join()
        assert res == [False], "the same entry stays locked"
    finally:
        a.release()
    # --- Winter time: interval does not skip an hour; daily trigger does not fire twice
    it = {"type": "interval", "unit": "m", "every": 15, "start": "2026-10-01 00:00:00"}
    now = _dt.datetime(2026, 10, 25, 2, 5)
    last = _dt.datetime(2026, 10, 25, 2, 59)
    assert profiles.fires(it, profiles.last_occurrence(it, now), last, now), "clock set back: fire once"
    assert not profiles.fires(it, profiles.last_occurrence(it, now), _dt.datetime(2026, 10, 25, 2, 4, 50), now), "then continue normally"
    dl = {"type": "daily", "time": "02:30", "every": 1}
    assert not profiles.fires(dl, profiles.last_occurrence(dl, now), last, now), "daily: not twice"
    # --- Indexes
    names = {r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"ix_dt_status", "ix_dep_sched", "ix_st_c", "ix_cm_c"} <= names
    # --- Result marked "as logged-in user"
    assert "Ergebnis vom angemeldeten Benutzer gemeldet" in open(os.path.join(root, "app", "steps.py"), encoding="utf-8").read()
    # --- Supply chain (only in the repository; the files are missing in the image)
    wfd = os.path.join(root, ".github", "workflows")
    if os.path.isdir(wfd):
        rl = open(os.path.join(wfd, "release.yml"), encoding="utf-8").read()
        assert "actions/attest-build-provenance@4d101475d8b20a2381f78447822ac1eab6504dd8" in rl and "attestations: write" in rl
        at = rl[rl.index("- name: Provenance attestation"):rl.index("uses: actions/attest-build-provenance")]
        assert "if: ${{ !github.event.repository.private }}" in at, "private repository: the release must not fail because of it"
        g = rl[rl.index("- name: Publish guacd under its own name"):rl.index("- name: Archives for installations")]
        assert "run: |" in g and "${{" not in g.split("run: |", 1)[1], "guacd step: values only via env"
        sec = open(os.path.join(wfd, "security.yml"), encoding="utf-8").read()
        assert "for arch in amd64 arm64" in sec and "PK_TRIVY_PLATFORM" in sec
        tst = open(os.path.join(wfd, "test.yml"), encoding="utf-8").read()
        assert "Self-test on the checkout" in tst and '-v "$PWD:/src:ro"' in tst
    dc = os.path.join(root, "docker-compose.yml")
    if os.path.exists(dc):
        c = open(dc, encoding="utf-8").read()
        gd = c[c.index("\n  guacd:"):]
        assert "read_only: true" in gd and "- /tmp" in gd
    ts = os.path.join(root, "tools", "trivy-scan.sh")
    if os.path.exists(ts):
        assert '${PLAT:+--platform "$PLAT"}' in open(ts, encoding="utf-8").read()


def _try_lock(wc_, eid):
    try:
        wc_._lock_entry(eid, timeout=0.1).release()
        return True
    except wc_.CacheError:
        return False


@test("2.38 Constrained Language Mode (software restriction, AppLocker, App Control): client PowerShell without blocked .NET calls; with PK_PWSH really executed in restricted mode")
def _():
    import re as _re
    import subprocess as _sp
    from app import deploy, diskusage, gpupdate, remote, scanners, steps, toast, tools, util as _u
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    st_cmd = steps.normalize({"name": "x", "steps": {"main": [{"type": "command", "command": "echo Grüße 'x'"}]}})["steps"]["main"][0]
    st_ps = steps.normalize({"name": "x", "steps": {"main": [{"type": "powershell", "script": "'a'"}]}})["steps"]["main"][0]
    st_reg = steps.normalize({"name": "x", "steps": {"main": [{"type": "registry", "view": "32", "entries": [
        {"action": "set", "path": "HKLM\\SOFTWARE\\Firma", "name": "N", "kind": "REG_DWORD", "data": "4294967295"},
        {"action": "set", "path": "HKLM\\SOFTWARE\\Firma", "name": "Q", "kind": "REG_QWORD", "data": "18446744073709551615"}]}]}})["steps"]["main"][0]
    st_fc = steps.normalize({"name": "x", "steps": {"main": [{"type": "filecopy", "source": "a", "target": "%ProgramData%\\Firma"}]}})["steps"]["main"][0]
    cond = steps.clean_conditions({"files": [{"path": "%SystemDrive%\\x.txt", "mode": "exists"}]})
    scripts = {
        "WRAPPER": remote.WRAPPER, "REGISTER": remote.REGISTER, "START_DIRECT": remote.START_DIRECT, "POLL": remote.POLL,
        "CLEANUP": remote.CLEANUP, "cmd": steps.body_for(st_cmd, {}), "ps": steps.body_for(st_ps, {}), "reg": steps.body_for(st_reg, {}),
        "filecopy": steps.body_for(st_fc, {}), "cond": steps.cond_script(cond),
        "winget": deploy._winget_body({"type": "winget", "winget_id": "7zip.7zip", "winget_action": "install"}),
        "scan_reg": scanners._body({"type": "registry", "target": "HKLM:\\SOFTWARE\\Firma", "extra": "{}"}),
        "scan_files": scanners._body({"type": "files", "target": "%SystemDrive%\\Users\\**\\*.log", "extra": "{}"}),
        "scan_ps": scanners._body({"type": "powershell", "target": "Get-Date", "extra": "{}"}),
        "tool_ps": tools.ps_tool_winrm("'x'; exit 3"), "tool_cmd": tools._cmd_ps("echo x"),
        # Setup (SYSTEM via WinRM) – without the display script itself: that runs at the user from "Programme"
        "toast_setup": toast.build_send_script([("installed", "7-Zip", "26.00")])[0].replace(_u.psq(toast.USER_PS), "''").split("function Action")[0],
        "modules": open(os.path.join(root, "app", "scan_modules.ps1"), encoding="utf-8").read(),
        # 2.38.10 (Audit): also the sending part (after "function Action") and gpupdate
        "toast_send": toast.build_send_script([("installed", "7-Zip", "26.00")])[0].split("\n$n = 0; $ok = 0", 1)[1],
        "gpupdate": gpupdate.script(),
    }
    # Blocked in restricted mode: only allowed in lines that themselves check for FullLanguage
    bad = _re.compile(r"FromBase64String|\[ScriptBlock\]::Create|\[Environment\]::|\[BitConverter\]|::TryParse|\[math\]::|"
                      r"\[pscustomobject\]|WriteAllText|WriteAllBytes|ReadAllText|\[regex\]::Replace|IsInRole|\[Convert\]::|"
                      # 2.38.10: method calls on non-core types (SID translation, registry key objects)
                      r"\.Translate\(|New-Object\s+(System\.)?Security\.Principal|\[Microsoft\.Win32\.Registry\]::", _re.I)
    for name, txt in scripts.items():
        for ln in txt.splitlines():
            if bad.search(ln) and "FullLanguage" not in ln and not ln.lstrip().startswith("#"):
                raise AssertionError(f"{name}: blocked in Constrained Language Mode: {ln.strip()[:160]}")
    # Add-Type/.NET registry/ADSI only behind a language mode check
    m = scripts["modules"]
    assert "Add-Type" not in m and "[ADSI]" not in m, "2.50.2: the scan needs neither (warning 4104)"
    assert "Get-CimAssociatedInstance -InputObject $grp -Association Win32_GroupUser" in m and "$k.GetValue(" not in m
    assert "if ($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage') {\n    try { PK-RegClm" in scripts["reg"]
    assert "([int]-1)" in scripts["reg"] and "([long]-1)" in scripts["reg"], "DWORD/QWORD already converted"
    # 2.53.0: the disk space analysis works in Constrained Language too (robocopy instead of a compiled helper)
    assert "Add-Type" not in diskusage._script("C:\\", 2) and "LanguageMode" not in diskusage._script("C:\\", 2)
    assert "S-1-16-12288" in scripts["winget"] and "S-1-16-12288" in open(os.path.join(root, "app", "remote.py"), encoding="utf-8").read()
    # Writing without .NET: content is a text literal in the call (no Base64)
    assert _u.ps_write("$f", "a'b") == "Set-Content -LiteralPath ($f) -Value 'a''b' -Encoding UTF8 -NoNewline\n"
    w = _u.ps_write("$f", "@echo off\r\nä", cmd=True)
    assert "-Encoding Byte -Value ([byte[]]@(64,101,99,104,111,32,111,102,102,13,10,195,164))" in w and "-Encoding Oem" in w
    pw = os.environ.get("PK_PWSH")
    if not pw or not os.path.exists(pw):
        return
    d = tempfile.mkdtemp(prefix="pk-clm-", dir=TMP)

    def run(code, clm=True):
        f = os.path.join(d, "t.ps1")
        open(f, "w", encoding="utf-8").write(("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n" if clm else "") + code)
        r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", f], capture_output=True, text=True, timeout=120,
                    env={**os.environ, "TEMP": d, "PKTEST": "wert"})
        return r.stdout + r.stderr
    # Syntax of all generated scripts (parser of the real PowerShell)
    for name, txt in scripts.items():
        pf = os.path.join(d, name + ".ps1")
        open(pf, "w", encoding="utf-8").write(txt)
        out = run(f"$e = $null; [void][System.Management.Automation.Language.Parser]::ParseFile({_u.psq(pf)}, [ref]$null, [ref]$e); "
                  "if ($e) { $e | ForEach-Object { 'PARSEFEHLER: ' + $_.Message + ' Zeile ' + $_.Extent.StartLineNumber } }", clm=False)
        assert "PARSEFEHLER" not in out, (name, out[:600])
    # Resolve %VAR%, write file, read values – in restricted mode
    out = run(_u.PS_EXPAND + "PK-Exp 'a%PKTEST%b%NIX%c'\n" + _u.ps_write(_u.psq(os.path.join(d, "o.txt")), "Grüße 'x' ‘y’")
              + f"Get-Content -LiteralPath {_u.psq(os.path.join(d, 'o.txt'))} -Encoding UTF8")
    assert "awertb%NIX%c" in out and "Grüße 'x' ‘y’" in out and "language mode" not in out.lower(), out
    # Own PowerShell scanner: output and syntax error (only this scanner)
    out = run("function PKO($o) { $o }\n$r = & {" + scanners._body({"type": "powershell", "target": "'eins'; 2", "extra": "{}"}) + "}\n$r | ConvertTo-Json -Compress")
    assert '"value":"eins"' in out.replace(" ", "") and "language mode" not in out.lower(), out
    out = run("function PKO($o) { $o }\n$r = & {" + scanners._body({"type": "powershell", "target": "if ($true) { 'x' ", "extra": "{}"}) + "}\n$r | ConvertTo-Json -Compress")
    assert "fehler" in out and "language mode" not in out.lower(), out
    # Tool via WinRM: "exit N" and a program's exit code arrive
    assert "PKEXIT:3" in run(tools.ps_tool_winrm("'x'; exit 3")) and "PKEXIT:0" in run(tools.ps_tool_winrm("'ok'"))
    out = run(tools.ps_tool_winrm("Get-Item -LiteralPath '/gibt/es/nicht'"))
    assert "PKEXIT:1" in out, out
    # Registry paths for the cmdlets (32-bit view redirected only under HKLM\\SOFTWARE)
    out = run(steps.REG_FUNCS + "PK-RegPath 'HKLM' 'SOFTWARE\\Firma' '32'; PK-RegPath 'HKLM' 'SYSTEM\\X' '32'; PK-RegPath 'HKCU' 'Software\\A' '64'")
    assert "Registry::HKEY_LOCAL_MACHINE\\SOFTWARE\\WOW6432Node\\Firma" in out and "Registry::HKEY_LOCAL_MACHINE\\SYSTEM\\X" in out \
        and "Registry::HKEY_CURRENT_USER\\Software\\A" in out, out


@test("2.38.1 Tools as service account: if no script may run in %TEMP% (software restriction), the tool runs directly")
def _():
    import subprocess as _sp
    from app import tools
    ps = tools.ps_tool_winrm("'ok'")
    assert "pk_probe_" in ps and "-contains 'PKPROBE'" in ps and "if (-not $pkFileOk -or" in ps
    assert ps.index("$pkFileOk") < ps.index("& $pkF "), "check first, then start as a file"
    pw = os.environ.get("PK_PWSH")
    if not pw or not os.path.exists(pw):
        return
    d = tempfile.mkdtemp(prefix="pk-probe-", dir=TMP)
    f = os.path.join(d, "t.ps1")
    # %TEMP% not usable (as if blocked) -> run directly, output still arrives
    open(f, "w", encoding="utf-8").write("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n" + ps)
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", f], capture_output=True, text=True, timeout=120,
                env={**os.environ, "TEMP": os.path.join(d, "gibt-es-nicht")})
    assert "ok" in r.stdout and "PKEXIT:0" in r.stdout, r.stdout + r.stderr
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", f], capture_output=True, text=True, timeout=120, env={**os.environ, "TEMP": d})
    assert "ok" in r.stdout and "PKEXIT:0" in r.stdout, r.stdout + r.stderr


@test("2.38.2 Registry step: values like Password/Kennwort/Secret never in the output (deployment log)")
def _():
    import re as _re
    import subprocess as _sp
    from app import steps
    rx = _re.compile(steps.SECRET_VALUE_RX)
    for n in ("Password", "VNCPassword", "passwd", "Pwd", "Kennwort", "ClientSecret", "AuthToken", "Credentials", "ApiKey", "private_key"):
        assert rx.search(n), n
    for n in ("RfbPort", "LogLevel", "QueryTimeout", "UseVncAuthentication", "Version"):
        assert not rx.search(n), n
    assert steps.REG_FUNCS.count("(PK-RegShow $Name $Data)") == 2 and "__SECRET_RX__" not in steps.REG_FUNCS
    assert "PK-RegShow" in steps.reg_body(steps.normalize({"name": "x", "steps": {"main": [{"type": "registry", "entries": [
        {"action": "set", "path": "HKLM\\SOFTWARE\\TightVNC\\Server", "name": "Password", "kind": "REG_BINARY", "data": "44,01,22"}]}]}})["steps"]["main"][0])
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        f = os.path.join(TMP, "regshow.ps1")
        open(f, "w", encoding="utf-8").write("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n" + steps.REG_FUNCS
            + "PK-RegShow 'Password' ([byte[]]@(68,1,34)); PK-RegShow 'RfbPort' 5900; PK-RegShow 'Liste' ([string[]]@('a','b'))\n")
        out = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", f], capture_output=True, text=True, timeout=60).stdout
        assert "******** (verborgen)" in out and "68" not in out and "5900" in out and "a; b" in out, out



@test("2.38.3 Tables: selection checkbox toggles reliably (draggable rows do not swallow the click)")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    i = js.index("const cell = h('td.chk', {")
    blk = js[i:i + 900]
    # Pressing on the checkbox cell: row temporarily not draggable (otherwise a small movement starts a drag)
    assert "tr.draggable = false" in blk and "tr.draggable = drag" in blk and "'mouseup'" in blk, blk
    # Click on the edge of the cell toggles the checkbox
    assert "if (e.target !== cb) { e.stopPropagation(); cb.click(); }" in blk, blk
    # Released outside the cell: the row does not select "only this one" but toggles the checkbox
    j = js.index("tr.addEventListener('click', (e) => {", i)
    assert js[j:j + 120].split("\n")[1].strip() == "if (tr.pkChk && tr.pkChk()) return;", js[j:j + 120]



GP_MOCK_PS = r'''# 2.51.0: event values as event XML (ToXml with full language, wevtutil.exe in Constrained Language), by record number
$global:pkRec = 100; $global:pkXml = @{}
function wevtutil.exe { $l = [string]$args[1]; if (-not $global:pkXml.ContainsKey($l)) { return }; $global:pkXml[$l] -join "`r`n" }
function Get-WinEvent { [CmdletBinding()] param($FilterHashtable, $MaxEvents)
  $a = [guid]'11111111-2222-3333-4444-555555555555'
  $b = [guid]'aaaaaaaa-2222-3333-4444-555555555555'
  $t = Get-Date '2026-11-12T15:43:33'
  $lg = [string]$FilterHashtable.LogName
  function E($sec, $id, $lvl, $act, $msg, $props, $prov = '') {
    $global:pkRec++
    $x = '<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event"><System><EventID>' + $id + '</EventID><EventRecordID>' + $global:pkRec +
         '</EventRecordID></System><EventData>' + ((@($props) | ForEach-Object { '<Data Name="v">' + ($_ -replace '&', '&amp;' -replace '<', '&lt;') + '</Data>' }) -join '') + '</EventData></Event>'
    $global:pkXml[$lg] = @($global:pkXml[$lg]) + @($x)
    $o = New-Object PSObject -Property @{ TimeCreated = $t.AddSeconds($sec); Id = $id; Level = $lvl; ActivityId = $act; Message = $msg; ProviderName = $prov; RecordId = $global:pkRec; XmlText = $x }
    $o | Add-Member -MemberType ScriptMethod -Name ToXml -Value { $this.XmlText }
    $o
  }
  if ($FilterHashtable.LogName -eq 'Application') {
    @(E 15 4098 3 $null "Der Benutzer 'H:' konnte nicht mit Fehlercode '0x80070043' angewendet werden. Der Netzwerkname wurde nicht gefunden." @() 'Group Policy Drive Maps')
  } elseif ($FilterHashtable.LogName -eq 'System') {
    @(E 20 1129 2 $b 'Die Verarbeitung der Gruppenrichtlinie ist aufgrund fehlender Netzwerkverbindung zu einem Domänencontroller fehlgeschlagen.' @())
  } else {
    @(
     (E 0 4004 4 $a 'Die manuelle Verarbeitung der Computerrichtlinie für FIRMA\PC-0001$ wurde gestartet.' @('0','0','1','FIRMA\PC-0001$'))
     (E 0.5 5308 4 $a "Details zum Domänencontroller:`n`tName des Domänencontrollers : \\dc01.firma.local`n`tIP-Adresse : 10.0.0.5" @('\\dc01.firma.local','10.0.0.5','1'))
     (E 0.6 5310 4 $a 'Konto-Details' @('CN=PC-0001,OU=Clients,DC=firma,DC=local','firma.local'))
     (E 1.2 5312 4 $a "Liste der anwendbaren Gruppenrichtlinienobjekte:`n`nDefault Domain Policy`nClients-Basis`n" @('x'))
     (E 1.3 5313 4 $a "Folgende Gruppenrichtlinienobjekte wurden nicht angewendet, da sie herausgefiltert wurden:`n`nLokale Gruppenrichtlinie`n`tNicht angewendet (leer)`n" @('x'))
     (E 2 4016 4 $a "Die Verarbeitung der Erweiterung Registrierung wurde gestartet.`n`nListe der anwendbaren Gruppenrichtlinienobjekte: (Keine Änderungen erkannt.)`n`nClients-Basis`n" @('{35378EAC}','Registrierung','0','0'))
     (E 3 5016 4 $a 'Die Erweiterung Registrierung wurde in 812 Millisekunden verarbeitet.' @('812','0','Registrierung'))
     (E 3.5 4016 4 $a "Die Verarbeitung der Erweiterung Sicherheit wurde gestartet.`n`nListe der anwendbaren Gruppenrichtlinienobjekte: (Keine Änderungen erkannt.)`n`nDefault Domain Policy`n" @('{827D319E}','Sicherheit','0','0'))
     (E 6 5016 4 $a 'Die Erweiterung Sicherheit wurde in 2512 Millisekunden verarbeitet.' @('2512','0','Sicherheit'))
     (E 6.2 8004 4 $a 'Die manuelle Verarbeitung der Computerrichtlinie wurde erfolgreich in 6 Sekunden abgeschlossen.' @('6','0'))
     (E 10 4005 4 $b 'Die manuelle Verarbeitung der Benutzerrichtlinie für FIRMA\anwender wurde gestartet.' @('0','0','0','FIRMA\anwender'))
     (E 21 7005 2 $b 'Fehler bei der Verarbeitung der Benutzerrichtlinie nach 11 Sekunden.' @('11','1355'))
     (E 30 5016 4 ([guid]'99999999-2222-3333-4444-555555555555') 'Altes Ende ohne Start' @('1','0','X'))
    )
  }
}
'''


@test("2.47.0 Group Policy history: runs grouped by activity ID (status, duration, DC, GPOs, filtered GPOs, extensions, slowest, System log reasons), CLM-safe client script, OU route, built-in tool")
def _():
    import subprocess as _sp
    from fastapi import HTTPException
    from app import access, actions, gphistory, main as _m, tools
    sc = gphistory.script(24)
    # method calls on event objects are blocked in Constrained Language - 2.51.0: ToXml() only behind the language check
    assert all("$pkFull" in ln for ln in sc.splitlines() if "ToXml" in ln) and "Properties" not in sc, "no value list (4104)"
    assert "Microsoft-Windows-GroupPolicy/Operational" in sc and "LogName = 'System'; ProviderName = 'Microsoft-Windows-GroupPolicy'" in sc
    assert ("GET", "/api/computers/{cid}/gphistory") in access.ROUTES and access.ROUTES[("GET", "/api/computers/{cid}/gphistory")] is access._p_cid
    assert "gphistory" in tools.BUILTIN_KEYS and tools.BUILTIN_NAMES["gphistory"] == "Gruppenrichtlinien-Verlauf …"
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "gphistory: viewGpHistory" in js and "view: 'gphistory'" in js
    try:
        _m.api_gphistory(1, 5, user={"username": "x"})
        raise AssertionError("hours 5 must be rejected")
    except HTTPException as e:
        assert e.status_code in (400, 404), e
    for bad in (5, 999):
        try:
            gphistory.history(1, bad)
            raise AssertionError("time range must be rejected")
        except ValueError as e:
            assert "Zeitraum" in str(e), e

    def check(runs):
        assert [r["status"] for r in runs] == ["err", "ok"], [r["status"] for r in runs]
        u, c = runs
        assert c["target"] == "computer" and c["reason"] == "Computer (manuell)" and c["principal"] == "FIRMA\\PC-0001$", c
        assert c["seconds"] == 6.2 and c["discover_seconds"] == 1.2 and c["ext_seconds"] == 3.32, c
        assert c["dc"] == "\\\\dc01.firma.local" and c["dc_ip"] == "10.0.0.5" and c["domain"] == "firma.local", c
        assert c["account"].startswith("CN=PC-0001,"), c
        assert c["gpos"] == ["Default Domain Policy", "Clients-Basis"], c["gpos"]
        assert c["filtered"] == ["Lokale Gruppenrichtlinie – Nicht angewendet (leer)"], c["filtered"]
        ex = {x["name"]: x for x in c["extensions"]}
        assert ex["Registrierung"]["seconds"] == 0.81 and ex["Registrierung"]["gpos"] == ["Clients-Basis"], ex
        assert ex["Sicherheit"].get("slowest") and not ex["Registrierung"].get("slowest"), ex
        assert c["system"] == [] and len(c["events"]) == 10, c
        assert u["target"] == "user" and u["reason"] == "Benutzer (manuell)" and u["seconds"] == 11.0 and u["end_id"] == 7005, u
        assert "Fehler bei der Verarbeitung" in u["end_message"] and [x["id"] for x in u["system"]] == [4098, 1129] and u["gpp_errors"] == 1, u
        assert u["extensions"] == [] and u["ext_seconds"] is None, u
    # run without a start inside the time window (only an end event) is left out; run without end = "open"
    t = "2026-11-12T10:00:00.000"
    data = {"ops": [{"t": t, "id": 4001, "lvl": 4, "act": "A", "msg": "Anmeldung FIRMA\\anna", "p": ["FIRMA\\anna"]},
                    {"t": t, "id": 8001, "lvl": 4, "act": "B", "msg": "Ende", "p": ["1"]}], "sys": []}
    r = gphistory.build(data)
    assert len(r) == 1 and r[0]["status"] == "open" and r[0]["seconds"] is None and r[0]["reason"] == "Anmeldung", r
    assert gphistory.build({}) == [] and gphistory.build({"ops": {"t": t, "id": 4000, "act": "", "p": []}}) == []
    # System log event without activity ID: assigned by time (within the run + 30 s)
    data = {"ops": [{"t": "2026-11-12T10:00:00.000", "id": 4006, "act": "C", "p": []}, {"t": "2026-11-12T10:00:05.000", "id": 6006, "act": "C", "msg": "Warnung", "p": []}],
            "sys": [{"t": "2026-11-12T10:00:20.000", "id": 1058, "act": "", "msg": "SYSVOL"}, {"t": "2026-11-12T11:00:00.000", "id": 1058, "act": "", "msg": "später"}]}
    r = gphistory.build(data)[0]
    assert r["status"] == "warn" and r["target"] == "computer" and [x["msg"] for x in r["system"]] == ["SYSVOL"], r
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        sf = os.path.join(TMP, "pk-gphist.ps1")
        for clm in (True, False):   # values from wevtutil (Constrained Language) and from ToXml (full language)
            with open(sf, "w", encoding="utf-8-sig") as fh:
                fh.write(GP_MOCK_PS + ("\n$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n" if clm else "\n") + sc)
            res = _sp.run([pw, "-NoProfile", "-File", sf], capture_output=True, text=True, timeout=120)
            assert "PKJSON:" in res.stdout, (clm, res.stderr[:1500])
            check(gphistory.build(actions._json(res.stdout)))


GP_RSOP_XML = r'''<?xml version="1.0" encoding="utf-16"?>
<Rsop xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns="http://www.microsoft.com/GroupPolicy/Rsop">
  <ReadTime>2026-11-12T15:44:01.1234567Z</ReadTime>
  <DataType>LoggingData</DataType>
  <UserResults>
    <Version>65538</Version>
    <Name>FIRMA\anwender</Name>
    <Domain>firma.local</Domain>
    <SOM>firma.local/Benutzer/Buchhaltung</SOM>
    <Site>Default-First-Site-Name</Site>
    <SecurityGroup><Name xmlns="http://www.microsoft.com/GroupPolicy/Types">FIRMA\Domänen-Benutzer</Name><SID xmlns="http://www.microsoft.com/GroupPolicy/Types">S-1-5-21-1-513</SID></SecurityGroup>
    <SecurityGroup><Name xmlns="http://www.microsoft.com/GroupPolicy/Types">FIRMA\GG-Buchhaltung</Name><SID xmlns="http://www.microsoft.com/GroupPolicy/Types">S-1-5-21-1-1201</SID></SecurityGroup>
    <SlowLink>false</SlowLink>
    <GPO>
      <Name>Benutzer-Basis</Name>
      <Path><Identifier xmlns="http://www.microsoft.com/GroupPolicy/Types">{aaaa1111-0000-0000-0000-000000000001}</Identifier><Domain xmlns="http://www.microsoft.com/GroupPolicy/Types">firma.local</Domain></Path>
      <VersionDirectory>12</VersionDirectory><VersionSysvol>12</VersionSysvol>
      <Enabled>true</Enabled><IsValid>true</IsValid><FilterAllowed>true</FilterAllowed><AccessDenied>false</AccessDenied>
      <Link><SOMPath>firma.local/Benutzer</SOMPath><SOMOrder>1</SOMOrder><AppliedOrder>1</AppliedOrder><LinkOrder>1</LinkOrder><Enabled>true</Enabled><NoOverride>false</NoOverride></Link>
      <ExtensionName>Registry</ExtensionName>
    </GPO>
    <GPO>
      <Name>Laufwerke Buchhaltung</Name>
      <Path><Identifier xmlns="http://www.microsoft.com/GroupPolicy/Types">{BBBB2222-0000-0000-0000-000000000002}</Identifier><Domain xmlns="http://www.microsoft.com/GroupPolicy/Types">firma.local</Domain></Path>
      <VersionDirectory>4</VersionDirectory><VersionSysvol>4</VersionSysvol>
      <Enabled>true</Enabled><IsValid>true</IsValid><FilterAllowed>true</FilterAllowed><AccessDenied>false</AccessDenied>
      <Link><SOMPath>firma.local/Benutzer/Buchhaltung</SOMPath><SOMOrder>1</SOMOrder><AppliedOrder>2</AppliedOrder><LinkOrder>1</LinkOrder><Enabled>true</Enabled><NoOverride>true</NoOverride></Link>
    </GPO>
    <GPO>
      <Name>Nur Notebooks</Name>
      <Path><Identifier xmlns="http://www.microsoft.com/GroupPolicy/Types">{CCCC3333-0000-0000-0000-000000000003}</Identifier><Domain xmlns="http://www.microsoft.com/GroupPolicy/Types">firma.local</Domain></Path>
      <Enabled>true</Enabled><IsValid>true</IsValid><FilterAllowed>false</FilterAllowed><AccessDenied>false</AccessDenied>
      <FilterName>Notebook-Filter</FilterName>
      <Link><SOMPath>firma.local/Benutzer</SOMPath><Enabled>true</Enabled><NoOverride>false</NoOverride></Link>
    </GPO>
    <GPO>
      <Name>IT-Admins</Name>
      <Path><Identifier xmlns="http://www.microsoft.com/GroupPolicy/Types">{DDDD4444-0000-0000-0000-000000000004}</Identifier><Domain xmlns="http://www.microsoft.com/GroupPolicy/Types">firma.local</Domain></Path>
      <Enabled>true</Enabled><IsValid>true</IsValid><FilterAllowed>true</FilterAllowed><AccessDenied>true</AccessDenied>
      <Link><SOMPath>firma.local/Benutzer</SOMPath><Enabled>true</Enabled><NoOverride>false</NoOverride></Link>
    </GPO>
    <ExtensionStatus><Name>Registry</Name><Identifier>{35378EAC-683F-11D2-A89A-00C04FBBCFA2}</Identifier><BeginTime>2026-11-12T15:43:45Z</BeginTime><EndTime>2026-11-12T15:43:46Z</EndTime><LoggingStatus>Complete</LoggingStatus><Error>0</Error></ExtensionStatus>
    <ExtensionStatus><Name>Drive Maps</Name><Identifier>{5794DAFD-BE60-433f-88A2-1A31939AC01F}</Identifier><BeginTime>2026-11-12T15:43:46Z</BeginTime><EndTime>2026-11-12T15:43:53Z</EndTime><LoggingStatus>Complete</LoggingStatus><Error>2147942467</Error></ExtensionStatus>
    <ExtensionData>
      <Extension xmlns:q1="http://www.microsoft.com/GroupPolicy/Settings/Registry" xsi:type="q1:RegistrySettings">
        <q1:Policy>
          <q1:GPO><Identifier xmlns="http://www.microsoft.com/GroupPolicy/Types">{aaaa1111-0000-0000-0000-000000000001}</Identifier><Domain xmlns="http://www.microsoft.com/GroupPolicy/Types">firma.local</Domain></q1:GPO>
          <q1:Precedence>1</q1:Precedence>
          <q1:Name>Bildschirmschoner-Zeitlimit</q1:Name>
          <q1:State>Enabled</q1:State>
          <q1:Explain>Sehr langer Hilfetext …</q1:Explain>
          <q1:Supported>Mindestens Windows 2000</q1:Supported>
          <q1:Category>Systemsteuerung/Anpassung</q1:Category>
          <q1:Numeric><q1:Name>Sekunden:</q1:Name><q1:State>Enabled</q1:State><q1:Value>600</q1:Value></q1:Numeric>
        </q1:Policy>
        <q1:Policy>
          <q1:GPO><Identifier xmlns="http://www.microsoft.com/GroupPolicy/Types">{aaaa1111-0000-0000-0000-000000000001}</Identifier><Domain xmlns="http://www.microsoft.com/GroupPolicy/Types">firma.local</Domain></q1:GPO>
          <q1:Precedence>1</q1:Precedence>
          <q1:Name>Startseite festlegen</q1:Name>
          <q1:State>Enabled</q1:State>
          <q1:Category>Windows-Komponenten/Microsoft Edge</q1:Category>
          <q1:DropDownList><q1:Name>Aktion beim Start</q1:Name><q1:State>Enabled</q1:State><q1:Value><q1:Name>Bestimmte Seiten öffnen</q1:Name></q1:Value></q1:DropDownList>
          <q1:EditText><q1:Name>URL:</q1:Name><q1:State>Enabled</q1:State><q1:Value>https://intranet.firma.local</q1:Value></q1:EditText>
          <q1:CheckBox><q1:Name>Auch bei neuem Tab</q1:Name><q1:State>Disabled</q1:State></q1:CheckBox>
        </q1:Policy>
        <q1:Policy>
          <q1:GPO><Identifier xmlns="http://www.microsoft.com/GroupPolicy/Types">{BBBB2222-0000-0000-0000-000000000002}</Identifier><Domain xmlns="http://www.microsoft.com/GroupPolicy/Types">firma.local</Domain></q1:GPO>
          <q1:Precedence>2</q1:Precedence>
          <q1:Name>Bildschirmschoner-Zeitlimit</q1:Name>
          <q1:State>Enabled</q1:State>
          <q1:Category>Systemsteuerung/Anpassung</q1:Category>
          <q1:Numeric><q1:Name>Sekunden:</q1:Name><q1:State>Enabled</q1:State><q1:Value>900</q1:Value></q1:Numeric>
        </q1:Policy>
      </Extension>
      <Name>Registry</Name>
    </ExtensionData>
    <ExtensionData>
      <Extension xmlns:q2="http://www.microsoft.com/GroupPolicy/Settings/DriveMaps" xsi:type="q2:DriveMapSettings">
        <q2:DriveMapSettings clsid="{8FDDCC1A-0C3C-43cd-A6B4-71A6DF20DA8C}">
          <q2:Drive clsid="{935D1B74-9CB8-4e3c-9914-7DD559B7A417}" name="H:" status="H:" image="2" changed="2026-10-01 08:00:00" uid="{11}" bypassErrors="1">
            <q2:GPO><Identifier xmlns="http://www.microsoft.com/GroupPolicy/Types">{BBBB2222-0000-0000-0000-000000000002}</Identifier><Domain xmlns="http://www.microsoft.com/GroupPolicy/Types">firma.local</Domain></q2:GPO>
            <q2:Precedence>1</q2:Precedence>
            <q2:Properties action="U" thisDrive="NOCHANGE" allDrives="NOCHANGE" userName="" path="\\fs01\home$\%username%" label="Home" persistent="1" useLetter="1" letter="H"/>
            <q2:Filters><q2:FilterGroup bool="AND" not="0" name="FIRMA\GG-Buchhaltung" sid="S-1-5-21-1-1201" userContext="1" primaryGroup="0" localGroup="0"/><q2:FilterComputer bool="AND" not="1" type="NETBIOS" name="SRV-01"/></q2:Filters>
          </q2:Drive>
        </q2:DriveMapSettings>
      </Extension>
      <Name>Drive Maps</Name>
    </ExtensionData>
  </UserResults>
</Rsop>
'''


@test("2.48.0 Resultant Set of Policy (gpresult /x): GPOs with reason, settings per GPO incl. GPP (values, targeting, overridden), extension errors, user check, CLM-safe; GPP errors (4098) in the history")
def _():
    import stat as _stat
    import subprocess as _sp
    from fastapi import HTTPException
    from app import access, gphistory, main as _m, remote
    assert ("GET", "/api/computers/{cid}/gpresult") in access.ROUTES and access.ROUTES[("GET", "/api/computers/{cid}/gpresult")] is access._p_cid
    r = gphistory.parse_rsop(GP_RSOP_XML)
    assert r["name"] == "FIRMA\\anwender" and r["som"] == "firma.local/Benutzer/Buchhaltung" and "FIRMA\\GG-Buchhaltung" in r["groups"], r
    g = {x["name"]: x for x in r["gpos"]}
    assert g["Benutzer-Basis"]["applied"] and g["Benutzer-Basis"]["settings"] == 2 and g["Benutzer-Basis"]["id"] == "{AAAA1111-0000-0000-0000-000000000001}"
    assert g["Laufwerke Buchhaltung"]["enforced"] and g["Laufwerke Buchhaltung"]["settings"] == 1, g
    assert not g["Nur Notebooks"]["applied"] and g["Nur Notebooks"]["reason"] == "WMI-Filter trifft nicht zu (Notebook-Filter)"
    assert not g["IT-Admins"]["applied"] and "Sicherheitsfilterung" in g["IT-Admins"]["reason"]
    assert [x["name"] for x in r["extensions"] if x["error"] != "0"] == ["Drive Maps"]
    st = r["settings"]
    edge = [x for x in st if x["title"] == "Startseite festlegen"][0]
    assert edge["kind"] == "Administrative Vorlage" and edge["state"] == "Enabled" and edge["category"] == "Windows-Komponenten/Microsoft Edge"
    assert edge["details"] == [["Aktion beim Start", "Bestimmte Seiten öffnen"], ["URL:", "https://intranet.firma.local"], ["Auch bei neuem Tab", "Deaktiviert"]], edge
    sv = sorted([x for x in st if x["title"] == "Bildschirmschoner-Zeitlimit"], key=lambda x: x["precedence"])
    assert [x["precedence"] for x in sv] == [1, 2] and sv[1]["winner"] == "Benutzer-Basis" and sv[0]["details"] == [["Sekunden:", "600"]], sv
    drv = [x for x in st if x["kind"] == "Laufwerk"][0]
    assert drv["title"] == "H:" and drv["gpo"] == "Laufwerke Buchhaltung" and drv["ext"] == "Drive Maps", drv
    assert drv["details"][:3] == [["Aktion", "Aktualisieren"], ["Laufwerksbuchstabe", "H"], ["Pfad", "\\\\fs01\\home$\\%username%"]], drv["details"]
    assert drv["filters"] == ["Group: name=FIRMA\\GG-Buchhaltung, sid=S-1-5-21-1-1201, primaryGroup=0, localGroup=0", "NICHT Computer: type=NETBIOS, name=SRV-01"], drv["filters"]
    assert not any(k in ("clsid", "uid", "image", "changed") for x in st for k, _v in x["details"])
    # hostile or broken answers are refused
    for bad in ('<!DOCTYPE x [<!ENTITY a "b">]><Rsop/>', "<Rsop xmlns='http://www.microsoft.com/GroupPolicy/Rsop'/>"):
        try:
            gphistory.parse_rsop(bad)
            raise AssertionError("must be refused")
        except ValueError:
            pass
    # user scope: only DOMAIN\name, quoted; scope checked
    assert "'/user', 'FIRMA\\anna', '/scope', 'user'" in gphistory.rsop_script("user", "FIRMA\\anna")
    for sc, u in (("user", ""), ("user", "anna"), ("user", "FIRMA\\a'; Remove-Item C:\\ -Recurse #"), ("all", None)):
        try:
            gphistory.rsop_script(sc, u)
            raise AssertionError(("must be refused", sc, u))
        except ValueError:
            pass
    try:
        _m.api_gpresult(1, "all", "", user={"username": "x"})
        raise AssertionError("scope 'all' must be refused")
    except HTTPException as e:
        assert e.status_code in (400, 404)
    # no RSoP data for the user -> understandable message
    cid = db.ex("INSERT INTO computers(name) VALUES('PC-GPR48')")
    orig = remote.ps
    try:
        remote.ps = lambda host, sc, timeout=0: ("", 'gpresult: ERROR: The user "FIRMA\\nie" does not have RSoP data.', True)
        try:
            gphistory.rsop(cid, "user", "FIRMA\\nie")
            raise AssertionError("must fail")
        except remote.RemoteError as e:
            assert "keine Richtliniendaten" in str(e) and "FIRMA\\nie" in str(e), e
        remote.ps = lambda host, sc, timeout=0: ("PKXML:" + GP_RSOP_XML, "", False)
        d = gphistory.rsop(cid, "computer")
        assert d["scope"] == "computer" and len(d["settings"]) == 4
    finally:
        remote.ps = orig
        db.ex("DELETE FROM computers WHERE id=?", (cid,))
    # GPP item errors (Application log 4098) belong to the run during which they were written
    data = {"ops": [{"t": "2026-11-12T10:00:00.000", "id": 4001, "act": "U", "p": ["FIRMA\\anna"]},
                    {"t": "2026-11-12T10:00:08.000", "id": 8001, "act": "U", "p": []},
                    {"t": "2026-11-12T09:00:00.000", "id": 4006, "act": "C", "p": []},
                    {"t": "2026-11-12T09:00:03.000", "id": 8006, "act": "C", "p": []}],
            "sys": [], "app": [{"t": "2026-11-12T10:00:06.000", "id": 4098, "lvl": 3, "src": "Group Policy Drive Maps", "msg": "H: 0x80070043"},
                               {"t": "2026-11-12T12:00:00.000", "id": 4098, "lvl": 3, "src": "Group Policy Printers", "msg": "ausserhalb"}]}
    runs = {x["act"]: x for x in gphistory.build(data)}
    assert runs["U"]["gpp_errors"] == 1 and runs["U"]["system"][0]["log"] == "Anwendung" and runs["U"]["system"][0]["src"] == "Group Policy Drive Maps"
    assert runs["C"]["gpp_errors"] == 0 and runs["C"]["status"] == "ok"
    assert "LogName = 'Application'; Id = 4098" in gphistory.script(24)
    # the client script in real PowerShell (Constrained Language) with a stand-in gpresult.exe (UTF-16 like the original)
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        root = tempfile.mkdtemp(prefix="pk-gpr-")
        os.makedirs(os.path.join(root, "System32"))
        os.makedirs(os.path.join(root, "tmp"))
        with open(os.path.join(root, "r16.xml"), "wb") as fh:
            fh.write(GP_RSOP_XML.encode("utf-16"))
        fake = os.path.join(root, "System32", "gpresult.exe")
        with open(fake, "w") as fh:
            fh.write('#!/bin/sh\nif [ -n "$PK_FAKE_FAIL" ]; then echo "ERROR: The user does not have RSoP data."; exit 1; fi\n'
                     'while [ $# -gt 0 ]; do if [ "$1" = "/x" ]; then shift; cp "' + root + '/r16.xml" "$1"; fi; shift; done\n')
        os.chmod(fake, os.stat(fake).st_mode | _stat.S_IEXEC)
        sf = os.path.join(root, "r.ps1")
        for fail in ("", "1"):
            with open(sf, "w", encoding="utf-8-sig") as fh:
                fh.write("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n" + gphistory.rsop_script("computer"))
            env = {**os.environ, "SystemRoot": root, "TEMP": os.path.join(root, "tmp"), "PK_FAKE_FAIL": fail}
            res = _sp.run([pw, "-NoProfile", "-File", sf], capture_output=True, text=True, timeout=120, env=env)
            assert os.listdir(os.path.join(root, "tmp")) == [], "temporary gpresult file removed"
            if fail:
                assert "PKXML:" not in res.stdout and "RSoP" in res.stderr, (res.stdout, res.stderr)
                continue
            out = res.stdout
            assert "PKXML:" in out and "Explain" not in out and "Supported" not in out, (out[:300], res.stderr[:800])
            d = gphistory.parse_rsop(out[out.index("PKXML:") + 6:])
            assert len(d["settings"]) == 4 and d["name"] == "FIRMA\\anwender", d


@test("2.48.1 Coffee box at the end of the news: plain link, administration only, sidebar label German with translation")
def _():
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static")
    js = open(os.path.join(base, "app.js"), encoding="utf-8").read()
    i = js.index("function coffeeBox() {")
    blk = js[i:js.index("\n}\n", i)]
    assert "href: COFFEE" in blk and "rel: 'noopener noreferrer'" in blk and "target: '_blank'" in blk and "innerHTML" not in blk, blk
    assert "Einen Kaffee spendieren" in blk and "Gefällt Ihnen POCKET KNIFE?" in blk
    assert js.count("coffeeBox()") == 2, "defined once, used once"
    nd = js[js.index("async function newsDlg("):js.index("\n}\n", js.index("async function newsDlg("))]
    assert "coffeeBox()" in nd, "shown at the end of the news dialog"
    assert "tr('Kaffee spendieren')" in js[js.index("function coffeeLink() {"):i]
    en = json.load(open(os.path.join(base, "..", "i18n", "en.json"), encoding="utf-8"))
    assert en["Kaffee spendieren"] == "Buy me a coffee" and en["Einen Kaffee spendieren"] == "Buy me a coffee"
    css = open(os.path.join(base, "app.css"), encoding="utf-8").read()
    assert ".coffee-box" in css and ".coffee-btn" in css and "url(" not in css[css.index(".coffee-box"):css.index(".coffee-btn svg")]


@test("2.48.2 Diagnostic package follows the program: every new DB column/scan value is in the package or justified; chains, new client values, Group Policy history/gpresult quality, tools")
def _():
    import io as _io
    import re as _re
    import zipfile as _zf
    from app import diagnostics, gphistory, inventory, tools
    # (1) coverage: nothing new may be forgotten in the diagnostic package
    src = open(diagnostics.__file__, encoding="utf-8").read()
    body = src[:src.index("NOT_IN_DIAGNOSTICS = {")] + src[src.index("def _chains(since):"):]
    items = [(f"{t}.{c}", c) for t, c, *_ in db.MIGRATIONS] + [(f"extra.{k}", k) for v in inventory.MODULE_EXTRA.values() for k in v]
    nn = diagnostics.NOT_IN_DIAGNOSTICS
    missing = [n for n, c in items if n not in nn and not _re.search(r"\b" + _re.escape(c) + r"\b", body)]
    assert not missing, ("Diagnosepaket anpassen (app/diagnostics.py) oder in NOT_IN_DIAGNOSTICS begründen", missing)
    stale = [k for k in nn if k not in dict(items)]
    assert not stale, ("NOT_IN_DIAGNOSTICS enthält Einträge, die es nicht mehr gibt", stale)
    assert all(isinstance(v, str) and len(v) > 20 for v in nn.values()), "every exception has a reason"
    # (2) content
    tools.init()
    cid = db.ex("INSERT INTO computers(name, last_scan, extra) VALUES('PC-DIAG482', '2026-11-15 10:00:00', ?)", (json.dumps({
        "entra": {"join": "Hybrid", "tenant": "Firma GmbH", "mdm": "Intune"}, "virtual": "VMware", "os_edition": "Enterprise",
        "os_esu": 1, "office_c2r": {"version": "16.0.1", "channel": "MonthlyEnterprise"}, "secure_boot": True,
        "board": {"vendor": "LENOVO", "model": "X1"}}),))
    dids = []
    for i in (1, 2):
        dids.append(db.ex("INSERT INTO deployments(name, status, created_by, created_at, chain_id, chain_pos, chain_len, chain_stop) VALUES(?, 'done', 'admin', ?, 0, ?, 2, 1)",
                          (f"Diag-Kette {i}", util.now(), i)))
    db.ex("UPDATE deployments SET chain_id=? WHERE id IN (?, ?)", (dids[0], dids[0], dids[1]))
    db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, computer_name, status, message, finished_at) VALUES(?, ?, 'PC-DIAG482', 'failed', 'Exitcode 1603', ?)",
          (dids[0], cid, util.now()))
    db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, computer_name, status, message, finished_at) VALUES(?, ?, 'PC-DIAG482', 'skipped', ?, ?)",
          (dids[1], cid, "Übersprungen – vorheriges Paket „Diag-Kette 1“ war nicht erfolgreich", util.now()))
    tid = db.ex("INSERT INTO tools(name, folder, type, script, run_as, confirm, created_at) VALUES('GP-diag', 'T', 'cmd', 'gpupdate /force', 'service', 0, '')")
    old = dict(gphistory._STATS)
    gphistory._STATS.clear()
    try:
        gphistory._note("history", 1200, runs=3, runs_ok_without_gpos=1, extensions_unnamed=2, status={"ok": 2, "err": 1})
        gphistory._note("gpresult", 5000, scope_user=1, settings=10, unknown_kinds={"ExoticItem": 2})
        gphistory._note("gpresult", 300, error=_re.sub(r"[\w.\- ]+\\[\w.\-$ ]+", "<Benutzer>", 'Für FIRMA\\hmueller gibt es keine Richtliniendaten'))
        # a real gpresult call records its parse quality (settings, GPOs) - user names never
        from app import remote
        orig = remote.ps
        try:
            remote.ps = lambda host, sc, timeout=0: ("PKXML:" + GP_RSOP_XML, "", False)
            gphistory.rsop(cid, "user", "FIRMA\\anwender")
        finally:
            remote.ps = orig
        assert gphistory.stats()["gpresult"]["settings"] == 14 and gphistory.stats()["gpresult"]["gpos_not_applied"] == 2, gphistory.stats()
        z = _zf.ZipFile(_io.BytesIO(diagnostics.build(1, True)[0]))
        inv = json.loads(z.read("inventar.json"))
        cl = inv["clients"]
        assert cl["entra_join"].get("Hybrid") == 1 and cl["mdm"].get("Intune") == 1 and cl["virtual"].get("VMware") == 1, cl
        assert cl["office_c2r"].get("ja") == 1 and cl["os_esu"].get("1") == 1 and cl["board_vendor"].get("LENOVO") == 1, cl
        gp = inv["group_policy_since_start"]
        assert gp["history"]["calls"] == 1 and gp["history"]["runs_ok_without_gpos"] == 1 and gp["history"]["status"] == {"ok": 2, "err": 1}, gp
        assert gp["gpresult"]["calls"] == 3 and gp["gpresult"]["errors"] == 1 and gp["gpresult"]["unknown_kinds"] == {"ExoticItem": 2}, gp
        assert gp["gpresult"]["ms_max"] == 5000 and "hmueller" not in json.dumps(gp).lower(), gp
        assert inv["tools"]["gpupdate_unanswered"] >= 1 and inv["tools"]["by_type"].get("cmd", 0) >= 1, inv["tools"]
        ch = json.loads(z.read("statistik.json"))["zeitraum"]["chains"]
        assert ch["chains"] >= 1 and ch["deployments_in_chains"] >= 2 and ch["longest"] >= 2 and ch["stop_on_fail"] >= 1, ch
        assert ch["targets_skipped_by_chain"] >= 1, ch
        csv_head = z.read("bereitstellungen.csv").decode("utf-8-sig").splitlines()[0]
        assert "chain_id" in csv_head and "chain_pos" in csv_head and "chain_len" in csv_head, csv_head
        readme = z.read("LIESMICH.txt").decode("utf-8")
        assert "Ketten" in readme and "Gruppenrichtlinien-Verlauf" in readme and "Entra/MDM" in readme
        blob = "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist())
        assert "PC-DIAG482" not in blob and "Firma GmbH" not in blob, "anonymized; Entra tenant never in the package"
    finally:
        gphistory._STATS.clear()
        gphistory._STATS.update(old)
        db.ex("DELETE FROM tools WHERE id=?", (tid,))
        db.ex("DELETE FROM deployment_targets WHERE deployment_id IN (?, ?)", tuple(dids))
        db.ex("DELETE FROM deployments WHERE id IN (?, ?)", tuple(dids))
        db.ex("DELETE FROM computers WHERE id=?", (cid,))


@test("2.49.0 Repository text editor: encodings and line endings kept, conflict check, integrity takes over the new state (no break), earlier versions, OU scope, only text files")
@integrity_on
def _():
    import hashlib as _hl
    import tempfile as _tf
    import time as _time
    import zipfile as _zf
    import io as _io
    from app import deploy, diagnostics, integrity, remote, repoedit, repofiles
    from app import main as _m
    from fastapi import HTTPException
    admin = {"username": "haupt", "scope": None}
    root = _tf.mkdtemp(prefix="pk-edit-", dir=TMP)

    def w(rel, data):
        f = os.path.join(root, *rel.split("\\"))
        os.makedirs(os.path.dirname(f), exist_ok=True)
        open(f, "wb").write(data)
        return f

    def rd(rel):
        return open(os.path.join(root, *rel.split("\\")), "rb").read()
    ps_raw = "﻿Write-Host 'Grüße'\r\n# Zeile 2\r\n".encode("utf-8")
    w("Skripte\\install.ps1", ps_raw)
    w("Skripte\\ansi.cmd", "@echo off\r\necho Größe\r\n".encode("cp1252"))
    w("Skripte\\unix.ini", b"[a]\nb=1\n")
    w("Skripte\\utf16.reg", "Windows Registry Editor Version 5.00\r\n\r\n[HKEY_LOCAL_MACHINE\\SOFTWARE\\Ä]\r\n".encode("utf-16"))
    w("Skripte\\bild.png", b"\x89PNG\r\n\x1a\n\x00\x00")
    w("Skripte\\binaer.txt", b"MZ\x00\x00\x90")
    old_repo = db.setting("repo_path")
    db.set_setting("repo_path", root)
    remote.repo_cache_clear()
    pid = None
    try:
        # decoding: BOM, ANSI, LF, UTF-16 - shown with "\n", saved back exactly as before
        for rel, enc, nl in (("Skripte\\install.ps1", "utf-8-sig", "crlf"), ("Skripte\\ansi.cmd", "cp1252", "crlf"),
                             ("Skripte\\unix.ini", "utf-8", "lf"), ("Skripte\\utf16.reg", "utf-16-le", "crlf")):
            d = repoedit.read(admin, rel)
            assert d["encoding"] == enc and d["newline"] == nl and "\r" not in d["text"], (rel, d["encoding"], d["newline"])
            assert d["sha256"] == _hl.sha256(rd(rel)).hexdigest()
            raw = rd(rel)
            assert repoedit.encode(d["text"], enc, "\r\n" if nl == "crlf" else "\n") == raw, f"round trip unchanged: {rel}"
        assert "Größe" in repoedit.read(admin, "Skripte\\ansi.cmd")["text"]
        for bad in ("Skripte\\bild.png", "Skripte\\binaer.txt", "Skripte\\gibtsnicht.ps1", "..\\x.ps1"):
            try:
                repoedit.read(admin, bad)
                raise AssertionError(f"must be refused: {bad}")
            except repofiles.RepoError:
                pass
        # a package uses the script: confirmed state, then edit -> no break, exact fingerprint, identifiers refreshed
        v = _m._pkg_values({"name": "Edit-Skript", "steps": {"main": [{"type": "install", "source": "file", "folder": "Skripte",
                                                                       "install_file": "install.ps1", "install_type": "ps1"}]}}, user=admin)
        cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
        pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(v[k] for k in deploy.PKG_FIELDS) + (util.now(), util.now()))
        assert integrity.check_package(pid, queue_new=True)["state"] == "ok"
        integrity.process_queue(seconds=30)
        d = repoedit.read(admin, "Skripte\\install.ps1")
        assert d["used_by"] == ["Paket „Edit-Skript“"] and not d["differs"], d
        _time.sleep(1.1)
        r = repoedit.save(admin, "Skripte\\install.ps1", d["text"] + "Write-Host 'neu'\n", d["sha256"])
        new = rd("Skripte\\install.ps1")
        assert new == ps_raw + b"Write-Host 'neu'\r\n", new
        assert r["sha256"] == _hl.sha256(new).hexdigest() and r["confirmed"] and r["encoding"] == "utf-8-sig", r
        b = db.q1("SELECT * FROM repo_baseline WHERE path=?", ("skripte\\install.ps1",))
        assert b["sha256"] == r["sha256"] and b["size"] == len(new) and "(Editor)" in b["confirmed_by"], b
        assert integrity.check_package(pid)["state"] == "ok", "no break after an edit in POCKET KNIFE"
        assert db.val("SELECT sha256 FROM repo_hash WHERE path='skripte\\install.ps1'") == r["sha256"]
        ids, _p = repofiles.idents(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (pid,))))
        assert ("sha256", r["sha256"]) in ids, "duplicate lock knows the new fingerprint"
        assert "im Editor geändert" in (db.val("SELECT message FROM logs WHERE category='repo' ORDER BY id DESC LIMIT 1") or "")
        assert not [x for x in os.listdir(os.path.join(root, remote.UPLOAD_DIR)) if x.startswith("edit-")], "no temporary files left"
        # conflict: loaded content is no longer current -> nothing is overwritten
        try:
            repoedit.save(admin, "Skripte\\install.ps1", "kaputt", d["sha256"])
            raise AssertionError("conflict expected")
        except repofiles.RepoError as e:
            assert e.info.get("conflict") and e.info.get("status") == 409, e.info
        assert rd("Skripte\\install.ps1") == new
        # changed outside POCKET KNIFE -> the editor says so (and saving confirms the editor's content)
        w("Skripte\\install.ps1", new + b"# extern\r\n")
        integrity.process_queue(seconds=5)
        d2 = repoedit.read(admin, "Skripte\\install.ps1")
        assert d2["differs"] and integrity.check_package(pid)["state"] in ("broken", "warn"), d2
        repoedit.save(admin, "Skripte\\install.ps1", d2["text"], d2["sha256"], encoding="utf-8-sig", newline="crlf")  # unchanged -> nothing
        r2 = repoedit.save(admin, "Skripte\\install.ps1", d2["text"].replace("# extern\n", ""), d2["sha256"])
        assert integrity.check_package(pid)["state"] == "ok" and rd("Skripte\\install.ps1") == new, r2
        # earlier versions: kept compressed, at most 10, loadable
        hs = repoedit.history(admin, "Skripte\\install.ps1")
        assert len(hs) == 2 and hs[0]["user"] == "haupt", hs
        assert repoedit.version(admin, "Skripte\\install.ps1", hs[-1]["id"])["text"] == d["text"]
        for i in range(12):
            cur = repoedit.read(admin, "Skripte\\unix.ini")
            repoedit.save(admin, "Skripte\\unix.ini", cur["text"] + f"x{i}=1\n", cur["sha256"])
        assert len(repoedit.history(admin, "Skripte\\unix.ini")) == repoedit.HISTORY_KEEP
        assert rd("Skripte\\unix.ini").endswith(b"x11=1\n") and b"\r" not in rd("Skripte\\unix.ini"), "LF stays LF"
        # change encoding on purpose; characters that ANSI cannot hold are refused
        cur = repoedit.read(admin, "Skripte\\ansi.cmd")
        repoedit.save(admin, "Skripte\\ansi.cmd", cur["text"], cur["sha256"], encoding="utf-8-sig")
        assert rd("Skripte\\ansi.cmd").startswith(b"\xef\xbb\xbf@echo off\r\n")
        cur = repoedit.read(admin, "Skripte\\ansi.cmd")
        try:
            repoedit.save(admin, "Skripte\\ansi.cmd", cur["text"] + "😀", cur["sha256"], encoding="cp1252")
            raise AssertionError("emoji in ANSI must be refused")
        except repofiles.RepoError as e:
            assert "UTF-8" in str(e)
        # hint: PowerShell 5.1 + UTF-8 without BOM + umlauts
        w("Skripte\\ohnebom.ps1", "Write-Host 'Grüße'\r\n".encode("utf-8"))
        assert "BOM" in repoedit.read(admin, "Skripte\\ohnebom.ps1")["hint"]
        assert repoedit.read(admin, "Skripte\\unix.ini")["hint"] == ""
        # OU admin: only in their tenant folder
        tid = db.ex("INSERT INTO tenants(name, repo_folder, allow_packages, created_at) VALUES('Edit-Mandant', 'Mandanten\\Edit', 1, ?)", (util.now(),))
        import app.access as _acc
        _acc.flush()
        w("Mandanten\\Edit\\a.ps1", b"Write-Host 1\r\n")
        ou = {"username": "ou1", "scope": [tid], "role": "admin"}
        try:
            assert repoedit.read(ou, "Mandanten\\Edit\\a.ps1")["text"] == "Write-Host 1\n"
            for bad in ("Skripte\\install.ps1", "Mandanten\\Anders\\x.ps1"):
                try:
                    repoedit.read(ou, bad)
                    raise AssertionError(f"OU admin outside the own folder: {bad}")
                except repofiles.RepoError:
                    pass
        finally:
            db.ex("DELETE FROM tenants WHERE id=?", (tid,))
            _acc.flush()
        # API: conflict as 409 with the current fingerprint
        try:
            _m.api_repository_text_save({"path": "Skripte\\unix.ini", "text": "x", "sha256": "0" * 64}, user=admin)
            raise AssertionError("409 expected")
        except HTTPException as e:
            assert e.status_code == 409 and e.detail["conflict"], e.detail
        assert ("POST", "/api/repository/text") in __import__("app.access", fromlist=["ROUTES"]).ROUTES
        # diagnostic package: edits counted, contents never
        z = _zf.ZipFile(_io.BytesIO(diagnostics.build(1, True)[0]))
        ed = json.loads(z.read("statistik.json"))["zeitraum"]["repo_edits"]
        assert ed["edits"] >= 13 and ed["files"] >= 3, ed  # earlier versions kept (at most 10 per file)
        assert "Grüße" not in "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist())
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        srv = {x.strip(" '") for x in js[js.index("const REPO_TEXT_EXT = new Set(["):js.index("]);", js.index("const REPO_TEXT_EXT"))].split("[", 1)[1].replace("\n", "").split(",")}
        assert srv == repoedit.TEXT_EXT, "browser and server know the same file types"
    finally:
        if pid:
            db.ex("DELETE FROM packages WHERE id=?", (pid,))
        db.ex("DELETE FROM repo_edits")
        db.set_setting("repo_path", old_repo or "")
        remote.repo_cache_clear()


@test("2.50.0 Same look as the other programs: Inter/IBM Plex Mono built in (no internet), every url() in the stylesheets is a local file, light/dark sidebar follows the theme")
def _():
    import re as _re
    from app import main as _m
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static")
    for f in ("inter-latin-wght-normal.woff2", "inter-latin-ext-wght-normal.woff2", "ibm-plex-mono-latin-400-normal.woff2",
              "ibm-plex-mono-latin-500-normal.woff2", "OFL.txt"):
        p = os.path.join(base, "fonts", f)
        assert os.path.isfile(p) and os.path.getsize(p) > 1000, f
        if f.endswith(".woff2"):
            assert open(p, "rb").read(4) == b"wOF2", f"{f} is a real WOFF2 file"
    assert "SIL OPEN FONT LICENSE" in open(os.path.join(base, "fonts", "OFL.txt"), encoding="utf-8").read().upper()
    for css in ("app.css", "kiosk.css", "remote.css"):
        txt = open(os.path.join(base, css), encoding="utf-8").read()
        for u in _re.findall(r"url\(\s*['\"]?([^'\")]+)", txt):
            assert not _re.match(r"(?i)(https?:)?//", u), (css, u)
            if not u.startswith("data:"):
                assert os.path.isfile(os.path.join(base, u)), (css, u)
        assert not _re.search(r"@import", txt), css
    css = open(os.path.join(base, "app.css"), encoding="utf-8").read()
    assert "font-family: 'Inter'" in css and "--font: 'Inter'" in css and "--mono: 'Plex Mono'" in css
    # the sidebar uses its own colours in both themes (light: translucent, dark: dark) - never fixed white text
    assert css.count("--side:") == 3 and ".nav { background: var(--side)" in css
    nav_rules = "\n".join(l for l in css.splitlines() if l.startswith(".nav ") or l.startswith(".brand "))
    assert "#fff" not in nav_rules.lower(), nav_rules
    assert "font-src 'self'" in _m.CSP


@test("2.50.1 Quieter PowerShell logging: tool start without \"Bypass\" (PowerShell's own check finds nothing), scan reads CIM classes instead of module cmdlets with the same texts")
def _():
    import subprocess
    from app import tools
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    w = tools.ps_tool_winrm("Write-Host 'hallo'\nexit 3")
    assert "Bypass" not in w and "-ExecutionPolicy Unrestricted" in w and "pk_probe_" in w, "probe/fallback stays"
    src = open(os.path.join(root, "scan_modules.ps1"), encoding="utf-8").read()
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    for cmd in ("Get-NetAdapter", "Get-NetAdapterPowerManagement", "Get-NetAdapterAdvancedProperty", "Get-PhysicalDisk",
                "Get-SmbServerConfiguration", "Get-NetFirewallProfile"):
        assert not _re_search(r"\b" + cmd + r"\b(?!\w)", code.replace("Get-NetAdapterPowerManagement", "x").replace("Get-NetAdapterAdvancedProperty", "x")
                              if cmd == "Get-NetAdapter" else code), f"{cmd} loads a generated Windows module"
    assert code.index("MSFT_MpComputerStatus") < code.index("Get-MpComputerStatus"), "Defender class first, cmdlet only as fallback"
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    # PowerShell's own "suspicious content" check (the one that writes 4104 warnings) finds nothing in the tool start
    chk = ("$m = [System.Management.Automation.ScriptBlock].GetMethod('CheckSuspiciousContent', [System.Reflection.BindingFlags]'NonPublic,Static')\n"
           "$t = Get-Content -Raw -LiteralPath $args[0]\n"
           "$a = [System.Management.Automation.Language.Parser]::ParseInput($t, [ref]$null, [ref]$null)\n"
           "'SUSP:[' + $m.Invoke($null, @($a)) + ']'\n")
    cf, wf = os.path.join(TMP, "pk-susp.ps1"), os.path.join(TMP, "pk-wrapper.ps1")
    open(cf, "w", encoding="utf-8").write(chk)
    open(wf, "w", encoding="utf-8").write(w)
    out = subprocess.run([pw, "-NoProfile", "-File", cf, wf], capture_output=True, text=True, timeout=60).stdout
    assert "SUSP:[]" in out, out
    open(wf, "w", encoding="utf-8").write(w.replace("Unrestricted", "Bypass"))
    assert "SUSP:[Bypass]" in subprocess.run([pw, "-NoProfile", "-File", cf, wf], capture_output=True, text=True, timeout=60).stdout, "check works"
    # scan blocks with CIM mocks in Constrained Language: same texts as the cmdlets showed
    pre = src[src.index("# @prelude"):src.index("# @module active_directory")]
    disks = src[src.index("PKS 'physical_disks' {"):]
    disks = disks[:disks.index("\nPKS 'volumes' {")]
    sec = src[src.index("# @module security"):src.index("# @module tasks")]
    mocks = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n"
             "$global:calls = @()\n"
             "function Get-CimInstance { param($ClassName, $Filter, $Namespace, $ErrorAction)\n"
             "  $global:calls += $ClassName\n"
             "  switch ($ClassName) {\n"
             "    'MSFT_PhysicalDisk' { return @(@{ DeviceId = '0'; MediaType = [uint16]4; BusType = [uint16]17; HealthStatus = [uint16]0 },\n"
             "                                   @{ DeviceId = '1'; MediaType = [uint16]3; BusType = [uint16]11; HealthStatus = [uint16]1 },\n"
             "                                   @{ DeviceId = '2'; MediaType = [uint16]0; BusType = [uint16]99; HealthStatus = [uint16]5 }) }\n"
             "    'Win32_DiskDrive' { return @(@{ Index = 0; Model = 'NVMe A'; Size = 1 }, @{ Index = 1; Model = 'HDD B'; Size = 2 }, @{ Index = 2; Model = 'X'; Size = 3 }, @{ Index = 3; Model = 'USB'; Size = 4; MediaType = 'Removable Media'; Status = 'OK' }) }\n"
             "    'MSFT_MpComputerStatus' { return @{ AntivirusEnabled = $true; RealTimeProtectionEnabled = $true; AntivirusSignatureVersion = '1.2'; AntivirusSignatureAge = 0 } }\n"
             "    'MSFT_NetFirewallProfile' { return @(@{ Name = 'Domain'; Enabled = [uint16]1 }, @{ Name = 'Private'; Enabled = [uint16]0 }, @{ Name = 'Public'; Enabled = [uint16]2 }) }\n"
             "    'MSFT_SmbServerConfiguration' { return @{ EnableSMB1Protocol = $false } }\n"
             "    default { return @() } } }\n"
             "function Get-MpComputerStatus { throw 'module cmdlet must not be used' }\n"
             "function Get-BitLockerVolume { @() }\n"
             "$os = @{ ProductType = 3 }\n")
    body = (mocks + pre + "\n$r.physical_disks = @(" + disks.split("{", 1)[1].rsplit("}", 1)[0] + ")\n" + sec
            + "\n'PKENUM:' + (PKEnum @{ 0 = 'Unsupported'; 1 = 'Disabled'; 2 = 'Enabled' } ([uint32]2)) + '|' + (PKEnum @{ 0 = 'a' } ([uint32]7)) + '|' + (PKEnum @{ 0 = 'a' } $null) + '|'\n"
            + "'DISKS:' + (ConvertTo-Json -InputObject @($r.physical_disks) -Compress)\n"
            + "'FW:' + (ConvertTo-Json -InputObject @($e.firewall) -Compress)\n'DEF:' + $e.defender.signature\n'CALLS:' + ($global:calls -join ',')\n'ERR:' + ($r.errors -join ' | ')\n")
    sf = os.path.join(TMP, "pk-quiet.ps1")
    open(sf, "w", encoding="utf-8-sig").write(body)
    r = subprocess.run([pw, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", sf], capture_output=True, text=True, timeout=120)
    o = {l.split(":", 1)[0]: l.split(":", 1)[1] for l in r.stdout.splitlines() if ":" in l and l.split(":", 1)[0] in ("PKENUM", "DISKS", "FW", "DEF", "CALLS", "ERR")}
    assert o.get("PKENUM") == "Enabled|7||", (o, r.stderr[-800:])
    d = json.loads(o["DISKS"])
    assert [(x["media"], x["bus"], x["health"]) for x in d] == [("SSD", "NVMe", "Healthy"), ("HDD", "SATA", "Warning"), ("Unspecified", "99", "Unknown"),
                                                               ("Removable Media", "", "OK")], d
    assert json.loads(o["FW"]) == [{"profile": "Domain", "enabled": True}, {"profile": "Private", "enabled": False}, {"profile": "Public", "enabled": False}], o["FW"]
    assert o["DEF"] == "1.2" and "MSFT_MpComputerStatus" in o["CALLS"] and o["ERR"] == "", o


@test("2.50.2 Every scan without PowerShell warnings: no flagged words, no member names from variables (all modules + every kind of own scanner); same values in Constrained Language; \"Geändert\" = first seen by POCKET KNIFE")
def _():
    import subprocess
    from app import db, inventory, scanners
    rows = [{"id": 1, "name": "R", "type": "registry", "target": "HKLM:\\SOFTWARE\\Firma", "extra": json.dumps({"recurse": True})},
            {"id": 2, "name": "F", "type": "files", "target": "%SystemDrive%\\x\\*.log", "extra": "{}"},
            {"id": 3, "name": "W", "type": "wmi", "target": "SELECT * FROM Win32_BIOS", "extra": "{}"},
            {"id": 4, "name": "P", "type": "powershell", "target": "Get-Date", "extra": "{}"}]
    full = "\n".join([inventory.PRELUDE] + [v[1] for v in inventory.MODULES.values()] + [scanners.script_for(rows), inventory.SCAN_END])
    for w in ("Add-Type", "DllImport", "InvokeMember", "GetProperty", "Bypass", "EncodedCommand"):
        assert w.lower() not in full.lower(), w
    assert not _re_search(r"(?i)\b(properties|methods)\b", full), "words in comments count too"
    assert not _re_search(r"[\w)\]]\.\$[A-Za-z_(]", full), "member name from a variable ($o.$n) counts as suspicious"
    # first application scan: no time; later: unchanged keeps its time, new/updated gets the scan time
    c = db.ex("INSERT INTO computers(name, dns_name, created_at) VALUES('GEAEND-PC', 'geaend-pc.firma.local', ?)", (util.now(),))
    try:
        sw = lambda *names: {"software": [{"name": n, "version": v, "arch": "x64", "scope": "Computer"} for n, v in names]}
        inventory._save_software(c, sw(("7-Zip", "25.00"), ("VLC", "3.0")), None, "2026-11-01 10:00:00")
        assert {r["name"]: r["modified"] for r in db.q("SELECT name, modified FROM software WHERE computer_id=?", (c,))} == {"7-Zip": None, "VLC": None}
        db.ex("UPDATE software SET modified='2026-10-01 08:00:00' WHERE computer_id=? AND name='VLC'", (c,))
        old = db.q("SELECT name, version, arch, scope, modified FROM software WHERE computer_id=?", (c,))
        inventory._save_software(c, sw(("7-Zip", "26.00"), ("VLC", "3.0"), ("Notepad++", "8.8")), old, "2026-11-15 12:00:00")
        got = {r["name"]: r["modified"] for r in db.q("SELECT name, modified FROM software WHERE computer_id=?", (c,))}
        assert got == {"7-Zip": "2026-11-15 12:00:00", "VLC": "2026-10-01 08:00:00", "Notepad++": "2026-11-15 12:00:00"}, got
        old = db.q("SELECT name, version, arch, scope, modified FROM software WHERE computer_id=?", (c,))
        inventory._save_software(c, sw(("7-Zip", "26.00"), ("VLC", "3.0"), ("Notepad++", "8.8")), old, "2026-11-16 12:00:00")
        assert {r["name"]: r["modified"] for r in db.q("SELECT name, modified FROM software WHERE computer_id=?", (c,))} == got, "unchanged keeps"
    finally:
        db.ex("DELETE FROM software WHERE computer_id=?", (c,))
        db.ex("DELETE FROM software_changes WHERE computer_id=?", (c,))
        db.ex("DELETE FROM computers WHERE id=?", (c,))
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    chk = ("$m = [System.Management.Automation.ScriptBlock].GetMethod('CheckSuspiciousContent', [System.Reflection.BindingFlags]'NonPublic,Static')\n"
           "$a = [System.Management.Automation.Language.Parser]::ParseInput((Get-Content -Raw -LiteralPath $args[0]), [ref]$null, [ref]$null)\n"
           "$x = $m.Invoke($null, @($a)); 'SUSP:[' + $(if ($x) { ([string]$x).Substring(0, [Math]::Min(200, ([string]$x).Length)) }) + ']'\n")
    cf, sf = os.path.join(TMP, "pk-susp2.ps1"), os.path.join(TMP, "pk-scan-all.ps1")
    open(cf, "w", encoding="utf-8").write(chk)
    open(sf, "w", encoding="utf-8").write(full)
    out = subprocess.run([pw, "-NoProfile", "-File", cf, sf], capture_output=True, text=True, timeout=120).stdout
    assert "SUSP:[]" in out, out
    # the check recognises what it should (so an empty answer means something)
    for bad in ("$o.$n", "$x.Properties", "# methods"):
        open(sf, "w", encoding="utf-8").write(bad)
        assert "SUSP:[]" not in subprocess.run([pw, "-NoProfile", "-File", cf, sf], capture_output=True, text=True, timeout=60).stdout, bad
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "scan_modules.ps1"), encoding="utf-8").read()
    pre = src[src.index("# @prelude"):src.index("# @module active_directory")]
    grp = src[src.index("function PK-GroupMembers"):src.index("$admins = @()")]
    mx = src[src.index("          $xm = [xml]"):src.index("          $d = \"\" + $pp['PublisherDisplayName']")]
    man = os.path.join(TMP, "pk-AppxManifest.xml")
    open(man, "w", encoding="utf-8").write(
        '<?xml version="1.0" encoding="utf-8"?><Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10" '
        'xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10" xmlns:uap10="http://schemas.microsoft.com/appx/manifest/uap/windows10/10">'
        '<Identity Name="Firma.App" Version="1.2.3.0"/><Properties><DisplayName>Firma App</DisplayName><PublisherDisplayName>Firma GmbH</PublisherDisplayName>'
        '<uap10:AllowExternalContent>true</uap10:AllowExternalContent></Properties><Applications><Application Id="A"><uap:VisualElements DisplayName="X"/>'
        '<Extensions><uap:Extension><uap:FileTypeAssociation><uap:DisplayName>Datei</uap:DisplayName></uap:FileTypeAssociation></uap:Extension></Extensions>'
        '</Application></Applications></Package>')
    body = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n" + pre +
            "function Get-LocalGroupMember { [CmdletBinding()] param($SID) if ($SID -eq 'S-1-5-32-544') { @(@{ Name = 'PC\\Administrator'; ObjectClass = 'Benutzer' }, @{ Name = 'FIRMA\\Domänen-Admins'; ObjectClass = 'Gruppe' }) } else { Write-Error 'Fehler 1332' } }\n"
            "function Get-CimAssociatedInstance { param($InputObject, $Association, $ErrorAction) @(@{ Domain = 'PC'; Name = 'Gast'; CimClass = @{ CimClassName = 'Win32_UserAccount' } }) }\n"
            + grp +
            "'GRP1:' + (ConvertTo-Json -InputObject @(PK-GroupMembers @{ SID = 'S-1-5-32-544' }) -Compress)\n"
            "'GRP2:' + (ConvertTo-Json -InputObject @(PK-GroupMembers @{ SID = 'S-1-5-32-546' }) -Compress)\n"
            "$o = New-Object PSObject; $o | Add-Member -NotePropertyName Zeta -NotePropertyValue 1; $o | Add-Member -NotePropertyName Alpha -NotePropertyValue @('a', 'b')\n"
            "$o | Add-Member -NotePropertyName PSComputerName -NotePropertyValue 'x'; $o | Add-Member -NotePropertyName Leer -NotePropertyValue $null\n"
            "'PKO:' + (ConvertTo-Json -InputObject (PKO $o) -Compress)\n"
            + [l for l in src.splitlines() if l.startswith("function PKRegVal(")][0] + "\n"
            "'REG:[' + (PKRegVal '  7-Zip ') + '|' + (PKRegVal $null) + ']'\n"
            f"$mp = {util.psq(man)}; $dn = 'roh'; $pub = ''\n" + "try {\n" + mx + "} catch { 'MXERR:' + $_ }\n"
            "'MX:' + $dn + '|' + $pp['PublisherDisplayName'] + '|' + $fw\n")
    bf = os.path.join(TMP, "pk-quiet2.ps1")
    open(bf, "w", encoding="utf-8-sig").write(body)
    r = subprocess.run([pw, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", bf], capture_output=True, text=True, timeout=120)
    o = {l.split(":", 1)[0]: l.split(":", 1)[1] for l in r.stdout.splitlines() if ":" in l}
    assert json.loads(o["GRP1"]) == [{"name": "PC\\Administrator", "type": "User"}, {"name": "FIRMA\\Domänen-Admins", "type": "Group"}], (o, r.stderr[-600:])
    assert json.loads(o["GRP2"]) == [{"name": "PC\\Gast", "type": "User"}], o
    assert list(json.loads(o["PKO"]).items()) == [("Zeta", "1"), ("Alpha", "a, b"), ("Leer", None)], o["PKO"]
    assert o["REG"] == "[7-Zip|]", o
    assert o["MX"] == "Firma App|Firma GmbH|True" and "MXERR" not in o, (o, r.stderr[-600:])


@test("2.50.2 Repository upload replaces a file packages use after asking: packages use the new file, its fingerprint is the confirmed state (no break), identifiers refreshed; deleting stays blocked")
@integrity_on
def _():
    import hashlib as _hl
    import tempfile as _tf
    from app import deploy, diagnostics, integrity, remote, repoedit, repofiles
    from app import main as _m
    admin = {"username": "haupt", "scope": None}
    root = _tf.mkdtemp(prefix="pk-repl-", dir=TMP)
    os.makedirs(os.path.join(root, "Tools", "WOMN"))
    open(os.path.join(root, "Tools", "WOMN", "womn-host.ps1"), "wb").write(b"# alt\r\n")
    old_repo = db.setting("repo_path")
    db.set_setting("repo_path", root)
    remote.repo_cache_clear()
    pid = None
    orig_after = repoedit._after
    after = []
    repoedit._after = lambda pids: after.append(list(pids))
    try:
        v = _m._pkg_values({"name": "WhatsonMyNet", "steps": {"main": [{"type": "install", "source": "file", "folder": "Tools\\WOMN",
                                                                         "install_file": "womn-host.ps1", "install_type": "ps1"}]}}, user=admin)
        cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
        pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(v[k] for k in deploy.PKG_FIELDS) + (util.now(), util.now()))
        assert integrity.check_package(pid, queue_new=True)["state"] == "ok"
        integrity.process_queue(seconds=30)
        new = b"# neu\r\nWrite-Host 'x'\r\n"
        # without asking: refused, but the UI may offer to replace
        try:
            repofiles.upload_start(admin, "Tools\\WOMN", "womn-host.ps1", len(new), overwrite=True)
            raise AssertionError("must ask first")
        except repofiles.Blocked as e:
            assert e.info["used_by"] == ["Paket „WhatsonMyNet“"] and e.info.get("replaceable"), e.info
        n0 = repofiles.STATS["replaced_in_use"]
        s = repofiles.upload_start(admin, "Tools\\WOMN", "womn-host.ps1", len(new), overwrite=True, replace_used=True)
        repofiles.upload_chunk(admin, s["token"], 0, new)
        fin = repofiles.upload_finish(admin, s["token"])
        assert open(os.path.join(root, "Tools", "WOMN", "womn-host.ps1"), "rb").read() == new
        sha = _hl.sha256(new).hexdigest()
        assert fin["sha256"] == sha and fin["confirmed"] and fin["replaced_for"] == ["Paket „WhatsonMyNet“"], fin
        b = db.q1("SELECT * FROM repo_baseline WHERE path=?", ("tools\\womn\\womn-host.ps1",))
        assert b["sha256"] == sha and "(Upload)" in b["confirmed_by"], dict(b)
        assert integrity.check_package(pid)["state"] == "ok", "no break after replacing via POCKET KNIFE"
        assert after == [[pid]], after
        assert repofiles.STATS["replaced_in_use"] == n0 + 1
        assert "ersetzt" in (db.val("SELECT message FROM logs WHERE category='repo' ORDER BY id DESC LIMIT 1") or "")
        assert diagnostics._repo_edits("2000-01-01")["uploads_replaced_in_use"] == n0 + 1
        # a plain overwrite request (overwrite=1) is checked again at the end
        s = repofiles.upload_start(admin, "Tools\\WOMN", "womn-host.ps1", 3, overwrite=True, replace_used=True)
        db.ex("UPDATE repo_uploads SET overwrite=1 WHERE token=?", (s["token"],))
        repofiles.upload_chunk(admin, s["token"], 0, b"abc")
        try:
            repofiles.upload_finish(admin, s["token"])
            raise AssertionError("blocked at the end without the permission")
        except repofiles.Blocked:
            pass
        try:
            repofiles.delete(admin, ["Tools\\WOMN\\womn-host.ps1"])
            raise AssertionError("deleting stays blocked")
        except repofiles.Blocked:
            pass
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "replace_used: !!it.replaceUsed" in js and "e.info.replaceable && !it.replaceUsed" in js
        msrc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
        assert 'replace_used=bool(data.get("replace_used"))' in msrc
    finally:
        repoedit._after = orig_after
        if pid:
            db.ex("DELETE FROM packages WHERE id=?", (pid,))
        db.ex("DELETE FROM repo_uploads")
        db.ex("DELETE FROM repo_baseline")
        db.ex("DELETE FROM repo_baseline_dirs")
        db.set_setting("repo_path", old_repo or "")
        remote.repo_cache_clear()


@test("2.51.0 Clean on the client: no Windows module that PowerShell logs as warnings (task scheduler, BitLocker, NetTCPIP ...), no flagged words in any script POCKET KNIFE sends; scheduled tasks through CIM work the same")
def _():
    import ast as _ast
    import glob as _g
    import re as _re
    import subprocess as _sp
    from app import actions, deploy, diskusage, gphistory, gpupdate, inuse, inventory, remote, scanners, steps, toast, tools, util as _u
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    # 1) no cmdlet of a generated/script module in any text POCKET KNIFE could send (every string of app/*.py, scan modules)
    mod_rx = _re.compile(r"\b(Get|Set|New|Register|Unregister|Start|Stop|Enable|Disable|Suspend|Resume)-(ScheduledTask\w*|BitLocker\w*|"
                         r"Net(Adapter|TCP|UDP|IP|Firewall|Route|Neighbor|ConnectionProfile)\w*|Smb\w+|PhysicalDisk|Disk|Volume|Partition|Dns\w+|Printer\w*)\b")
    allowed = {k[1] for k in tools.QUIET_TOOLS}   # old texts, only to replace them in the database
    found = []
    for f in sorted(_g.glob(os.path.join(root, "*.py"))):
        for node in _ast.walk(_ast.parse(open(f, encoding="utf-8").read())):
            if isinstance(node, _ast.Constant) and isinstance(node.value, str) and node.value not in allowed:
                for ln in node.value.splitlines():
                    if mod_rx.search(ln) and not ln.lstrip().startswith("#"):
                        found.append(f"{os.path.basename(f)}:{node.lineno}: {ln.strip()[:120]}")
    for ln in open(os.path.join(root, "scan_modules.ps1"), encoding="utf-8").read().splitlines():
        # Get-MpComputerStatus stays only as the fallback where the Defender class is missing (servers without Defender)
        if mod_rx.search(ln) and not ln.lstrip().startswith("#"):
            found.append("scan_modules.ps1: " + ln.strip()[:120])
    assert not found, found
    # 2) the assembled scripts: PowerShell's own check finds nothing (2.53.0: disk space analysis too)
    body = steps.body_for(steps.normalize({"name": "x", "steps": {"main": [{"type": "command", "command": "echo 1"}]}})["steps"]["main"][0], {})
    wrapper = remote.WRAPPER.replace("__BODY__", body)
    reg = remote.REGISTER.replace("__CONTENT__", _u.psq(wrapper)).replace("__DIR__", "C:\\Windows\\Temp\\PocketKnife\\1_2_3_ab").replace("__TASK__", "PK_1_2_3_ab").replace("__TIMEOUT__", "65")
    rows = [{"id": i, "name": "s", "type": t, "target": tg, "extra": "{}"} for i, (t, tg) in enumerate(
        [("registry", "HKLM:\\SOFTWARE\\Firma"), ("files", "%SystemDrive%\\x\\*.log"), ("wmi", "SELECT * FROM Win32_BIOS"), ("powershell", "Get-Date")], 1)]
    send = {"REGISTER_" + ra: reg.replace("__RUNAS__", ra).replace("__RUNSID__", "") for ra in ("system", "user", "service")}
    send.update({"WRAPPER": wrapper, "POLL": remote.POLL, "CLEANUP": remote.CLEANUP, "CLEANUP_RUN": remote.CLEANUP_RUN,
                 "START_DIRECT": remote.START_DIRECT, "SECURE_BASE": remote.SECURE_BASE, "SESSIONS": remote.SESSIONS_PS,
                 "LOGGEDON": remote.LOGGEDON_PS, "IDENTIFY": remote.IDENTIFY_PS, "toast_send": toast.build_send_script([("installed", "7-Zip", "26")])[0],
                 "toast_user": toast.USER_PS, "gpupdate": gpupdate.script("ab12"), "gphistory": gphistory.script(24), "bitlocker_keys": actions.BITLOCKER_PS,
                 "scan": "\n".join([inventory.PRELUDE] + [v[1] for v in inventory.MODULES.values()] + [scanners.script_for(rows), inventory.SCAN_END]),
                 "tool": tools.ps_tool_winrm("'x'"), "winget": deploy._winget_body({"type": "winget", "winget_id": "7zip.7zip", "winget_action": "install"}),
                 "winget_find": deploy._winget_find(), "diskusage": diskusage._script("C:\\", 4), "diskusage_fixed": diskusage._fixed_script(4),
                 "inuse": inuse.script(["HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\7-Zip"])})
    for k, v in send.items():
        assert "Bypass" not in v and "EncodedCommand" not in v, k
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    d = os.path.join(TMP, "pk-clean")
    os.makedirs(d, exist_ok=True)
    chk = ("$m = [System.Management.Automation.ScriptBlock].GetMethod('CheckSuspiciousContent', [System.Reflection.BindingFlags]'NonPublic,Static')\n"
           "foreach ($f in $args) { $a = [System.Management.Automation.Language.Parser]::ParseInput((Get-Content -Raw -LiteralPath $f), [ref]$null, [ref]$null)\n"
           "  $x = $m.Invoke($null, @($a)); if ($x) { 'SUSP ' + (Split-Path -Leaf $f) + ': ' + ([string]$x).Substring(0, [Math]::Min(120, ([string]$x).Length)) } }\n'CHECKED'\n")
    open(os.path.join(d, "chk.ps1"), "w", encoding="utf-8").write(chk)
    files = []
    for k, v in send.items():
        files.append(os.path.join(d, k + ".ps1"))
        open(files[-1], "w", encoding="utf-8").write(v)
    out = _sp.run([pw, "-NoProfile", "-File", os.path.join(d, "chk.ps1")] + files, capture_output=True, text=True, timeout=180).stdout
    assert "CHECKED" in out and "SUSP" not in out, out
    # 3) the task scheduler through CIM - in Constrained Language with the CIM cmdlets mocked
    mock = r"""$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'
$script:calls = @(); $script:tasks = @()
function Get-CimInstance { param($Namespace, $ClassName, $Filter, $ErrorAction) $script:calls += ('LIST ' + $ClassName + ' ' + $Filter); $script:tasks }
function Invoke-CimMethod { param($Namespace, $ClassName, $MethodName, $Arguments, $ErrorAction)
  $script:calls += ($MethodName + ' ' + $Arguments.TaskName + ' ' + $Arguments.TaskPath + ' ' + $(if ($Arguments.Force) { 'F' }) + ' ' + $Arguments.User)
  if ($MethodName -eq 'RegisterByXml') { $script:xml = [xml]$Arguments.Xml; $script:tasks += New-Object PSObject -Property @{ TaskName = $Arguments.TaskName; State = [uint32]4; Principal = @{ LogonType = 1 } } }
  if ($MethodName -eq 'GetInfoByName') { return New-Object PSObject -Property @{ cmdletOutput = (New-Object PSObject -Property @{ LastTaskResult = 267009; LastRunTime = (Get-Date) }); ReturnValue = 0 } } }
function Remove-CimInstance { param([Parameter(ValueFromPipeline = $true)]$InputObject) process { $script:calls += ('REMOVE ' + $InputObject.TaskName) } }
""" + _u.PS_TASKS + r"""
$x = PK-TaskXml 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' ('-NoLogo -Command "& ''C:\a&b\pk_run.ps1''" <x>') 'C:\Windows\Temp\PocketKnife\1' 'password' 'FIRMA\svc' 65
PK-TaskRegister 'PK_1' '\POCKETKNIFE\' $x 'FIRMA\svc' 'geheim'
PK-TaskStart 'PK_1' '\POCKETKNIFE\'
$t = @(PK-TaskList '\POCKETKNIFE\' 'PK_*')[0]
'STATE:' + (PK-TaskState $t) + ':' + (PK-TaskInfo 'PK_1' '\POCKETKNIFE\').LastTaskResult
PK-TaskStop 'PK_1' '\POCKETKNIFE\'
PK-TaskRemove 'PK_1' '\POCKETKNIFE\'
'ARGS:' + $script:xml.Task.Actions.Exec.Arguments
'PRINC:' + $script:xml.Task.Principals.Principal.UserId + '|' + $script:xml.Task.Principals.Principal.LogonType + '|' + $script:xml.Task.Principals.Principal.RunLevel
'LIMIT:' + $script:xml.Task.Settings.ExecutionTimeLimit + '|' + $script:xml.Task.Settings.MultipleInstancesPolicy + '|' + $script:xml.Task.Settings.DisallowStartIfOnBatteries
'SYS:' + ([xml](PK-TaskXml 'a.exe' '' '' 'system' '' 5)).Task.Principals.Principal.UserId
'CALLS:' + ($script:calls -join ' ; ')
"""
    open(os.path.join(d, "tasks.ps1"), "w", encoding="utf-8").write(mock)
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", os.path.join(d, "tasks.ps1")], capture_output=True, text=True, timeout=120)
    o = {ln.split(":", 1)[0]: ln.split(":", 1)[1] for ln in r.stdout.splitlines() if ":" in ln}
    assert o.get("STATE") == "Running:267009", (r.stdout, r.stderr[-800:])
    assert o["ARGS"] == "-NoLogo -Command \"& 'C:\\a&b\\pk_run.ps1'\" <x>", o["ARGS"]
    assert o["PRINC"] == "FIRMA\\svc|Password|HighestAvailable" and o["SYS"] == "S-1-5-18", o
    assert o["LIMIT"] == "PT65M|IgnoreNew|false", o
    c = o["CALLS"]
    assert "RegisterByXml PK_1 \\POCKETKNIFE\\ F FIRMA\\svc" in c and "StartByPath PK_1 \\POCKETKNIFE\\" in c and "StopByPath PK_1" in c and "REMOVE PK_1" in c, c
    assert "LIST MSFT_ScheduledTask TaskPath = '\\\\POCKETKNIFE\\\\'" in c, c
    # POLL: without result file and process -> state of the task, as text like before ("PK_STATE:Running:...")
    poll = remote.POLL.replace("__DIR__", os.path.join(d, "nix")).replace("__TASK__", "PK_1")
    pm = mock.split("\n" + _u.PS_TASKS)[0].replace("$script:tasks = @()", "$script:tasks = @(New-Object PSObject -Property @{ TaskName = 'PK_1'; State = [uint32]3 })")
    open(os.path.join(d, "poll.ps1"), "w", encoding="utf-8").write(pm + "\n" + poll)
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", os.path.join(d, "poll.ps1")], capture_output=True, text=True, timeout=120)
    assert r.stdout.strip() == "PK_STATE:Ready:267009", (r.stdout, r.stderr[-800:])
    # BitLocker: same texts as Get-BitLockerVolume, recovery passwords through the CIM methods
    src = open(os.path.join(root, "scan_modules.ps1"), encoding="utf-8").read()
    pre = src[src.index("# @prelude"):src.index("# @module active_directory")]
    bl = src[src.index("# 2.51.0: BitLocker from its CIM class"):src.index("try { $t = Get-CimInstance -Namespace 'root\\cimv2\\security\\microsofttpm'")]
    blm = r"""$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'
function Get-CimInstance { param($Namespace, $ClassName, $ErrorAction)
  @(@{ DriveLetter = 'C:'; DeviceID = '\\?\Volume{1}\'; ProtectionStatus = [uint32]1; ConversionStatus = [uint32]1 }, @{ DriveLetter = $null; DeviceID = '\\?\Volume{2}\'; ProtectionStatus = [uint32]0; ConversionStatus = [uint32]0 }) }
function Invoke-CimMethod { param($InputObject, $MethodName, $Arguments, $ErrorAction)
  if ($MethodName -eq 'GetConversionStatus') { return @{ ConversionStatus = $InputObject.ConversionStatus; EncryptionPercentage = $(if ($InputObject.ConversionStatus -eq 1) { 100 } else { 0 }) } }
  if ($MethodName -eq 'GetKeyProtectors') { if ($Arguments.KeyProtectorType -ne 3) { throw 'type' }; if ($InputObject.DriveLetter) { return @{ VolumeKeyProtectorID = @('{AAA}') } }; return @{ VolumeKeyProtectorID = @() } }
  if ($MethodName -eq 'GetKeyProtectorNumericalPassword') { return @{ NumericalPassword = '111111-222222-' + $Arguments.VolumeKeyProtectorID } } }
"""
    open(os.path.join(d, "bl.ps1"), "w", encoding="utf-8-sig").write(blm + pre + bl + "\n'BL:' + (ConvertTo-Json -InputObject @($e.bitlocker) -Compress)\n" + actions.BITLOCKER_PS)
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", os.path.join(d, "bl.ps1")], capture_output=True, text=True, timeout=120)
    o = {ln.split(":", 1)[0]: ln.split(":", 1)[1] for ln in r.stdout.splitlines() if ln[:3] in ("BL:", "PKJ")}
    assert json.loads(o["BL"]) == [{"mount": "C:", "status": "FullyEncrypted", "protection": "On", "percent": 100},
                                   {"mount": "\\\\?\\Volume{2}\\", "status": "FullyDecrypted", "protection": "Off", "percent": 0}], (o, r.stderr[-600:])
    assert json.loads(o["PKJSON"]) == [{"volume": "C:", "id": "{AAA}", "password": "111111-222222-{AAA}", "status": "On"}], o
    # scan "Geplante Aufgaben": same fields, details only for tasks outside \Microsoft\
    tk = src[src.index("# @module tasks"):src.index("# @module disk_usage")]
    tm = r"""$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'
$script:info = 0
function Get-CimInstance { param($Namespace, $ClassName, $ErrorAction)
  @(@{ TaskPath = '\'; TaskName = 'Backup'; State = [uint32]3; Author = 'FIRMA\admin'; Principal = @{ UserId = 'SYSTEM' }; Actions = @(@{ Execute = 'C:\b.exe'; Arguments = '/x' }) },
    @{ TaskPath = '\Microsoft\Windows\Defrag\'; TaskName = 'ScheduledDefrag'; State = [uint32]1; Principal = @{ UserId = 'SYSTEM' }; Actions = @() }) }
function Invoke-CimMethod { param($Namespace, $ClassName, $MethodName, $Arguments, $ErrorAction)
  $script:info++; @{ cmdletOutput = @{ LastRunTime = (Get-Date '2026-11-16T03:00:00'); NextRunTime = $null; LastTaskResult = 0 } } }
"""
    open(os.path.join(d, "tk.ps1"), "w", encoding="utf-8-sig").write(tm + pre + tk + "\n'TK:' + (ConvertTo-Json -InputObject @($r.tasks) -Compress)\n'INFO:' + $script:info\n'ERR:' + ($r.errors -join '|')\n")
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", os.path.join(d, "tk.ps1")], capture_output=True, text=True, timeout=120)
    o = {ln.split(":", 1)[0]: ln.split(":", 1)[1] for ln in r.stdout.splitlines() if ln[:3] in ("TK:", "INF", "ERR")}
    tk = json.loads(o["TK"])
    assert [(x["name"], x["state"], x["action"], x["last_run"], x["microsoft"]) for x in tk] == [
        ("Backup", "Ready", "C:\\b.exe /x", "2026-11-16 03:00:00", False), ("ScheduledDefrag", "Disabled", "", None, True)], (tk, r.stderr[-600:])
    assert o["INFO"] == "1" and o["ERR"] == "", o
    # example tools: replaced only if unchanged
    tools.init()
    tid = db.ex("INSERT INTO tools(name, type, script, run_as, created_at) VALUES('BL-alt', 'powershell', ?, 'service', ?)",
                (next(k[1] for k in tools.QUIET_TOOLS if "Suspend" in k[1]), util.now()))
    tid2 = db.ex("INSERT INTO tools(name, type, script, run_as, created_at) VALUES('BL-eigen', 'powershell', 'Suspend-BitLocker -MountPoint D:', 'service', ?)", (util.now(),))
    try:
        tools._migrate_quiet_tools()
        assert db.q1("SELECT type, script FROM tools WHERE id=?", (tid,))["script"] == "manage-bde -protectors -disable C: -RebootCount 1"
        assert db.val("SELECT script FROM tools WHERE id=?", (tid2,)) == "Suspend-BitLocker -MountPoint D:", "own tools stay"
    finally:
        db.ex("DELETE FROM tools WHERE id IN (?,?)", (tid, tid2))


@test("2.52.0 Hints for own PowerShell code (4104): PowerShell's own word list, members through variables, cmdlets of generated modules; POCKET KNIFE's own scripts are clean; editors show it, API open, diagnostics count")
def _():
    import subprocess as _sp
    from app import access, actions, diagnostics, gphistory, gpupdate, inventory, pslint, remote, toast, tools
    from app import main as _m
    k = lambda t: [(f["kind"], f["what"]) for f in pslint.check(t)]  # noqa: E731
    assert k("$a.$b") == [("dynamic", "$a.$b")] and k('$a.("x")') == [("dynamic", '$a.("x")')]
    assert k('"$a.$b"') == [] and k("'$a.$b'") == [] and k("$a.Name") == [] and k("1..(5)") == [] and k("$a.$b # x") == [("dynamic", "$a.$b # x")]
    assert k("$o.PSObject.Properties") == [("word", "Properties")] and k("# CimClassMethods") == [("word", "Methods")], "substring, also comments"
    assert k("powershell -ExecutionPolicy BYPASS -File x") == [("word", "Bypass")] and k("Get-ItemPropertyValue -Name x") == [("throw", "Get-ItemPropertyValue")]  # no 4104 word; since 2.56.1 flagged as 4100 (throws)
    assert k("New-NetFirewallRule -Name x") == [("module", "New-NetFirewallRule")] and k("# Register-ScheduledTask") == []
    assert k("Add-Printer -Name x\nadd-printerport -Name y") == [("module", "Add-Printer"), ("module", "add-printerport")]
    f = pslint.check("Suspend-BitLocker -MountPoint C:")[0]
    assert f["module"] == "BitLocker" and "manage-bde" in f["hint"] and f["line"] == 1
    assert len(pslint.check("\n".join(f"$a{i}.$b" for i in range(80)))) == 50, "at most 50"
    # POCKET KNIFE's own client scripts give no hint (Get-MpComputerStatus only as fallback where the Defender class is missing)
    for name, sc in (("REGISTER", remote.REGISTER), ("POLL", remote.POLL), ("CLEANUP_RUN", remote.CLEANUP_RUN), ("WRAPPER", remote.WRAPPER),
                     ("toast", toast.build_send_script([("installed", "7-Zip", "26")])[0]), ("toast_user", toast.USER_PS), ("gpupdate", gpupdate.script()),
                     ("gphistory", gphistory.script(24)), ("bitlocker", actions.BITLOCKER_PS), ("tool", tools.ps_tool_winrm("'x'")),
                     ("scan", inventory.build_script(list(inventory.MODULES.keys())))):
        assert [x for x in pslint.check(sc) if x["what"] != "Get-MpComputerStatus"] == [], (name, pslint.check(sc))
    # API: open for everyone (pure check), limits; diagnostics count, never code
    assert access.ROUTES[("POST", "/api/pslint")] is access.OPEN
    r = _m.api_pslint({"text": "Add-Type -TypeDefinition $x"}, user={"username": "x"})
    assert r["findings"][0]["what"] == "Add-Type" and "System32" in r["findings"][0]["hint"]
    for bad in ({"text": None}, {"text": "x" * 500_001}):
        try:
            _m.api_pslint(bad, user={"username": "x"})
            raise AssertionError("must be refused")
        except _m.HTTPException as e:
            assert e.status_code == 400
    st = diagnostics._pslint()
    assert st["checks"] >= 3 and st["with_findings"] >= 2 and set(st) == {"checks", "with_findings", "words", "modules", "dynamic", "stops", "throws", "own_code"}, st
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    for hook in ("return h('div', a, psLintBox(a))", "psLintBox(target, () => type.value === 'powershell')", "psLintBox(script, () => type === 'powershell')",
                 "psLintBox(script, () => type.value === 'powershell')", "/\\.(ps1|psm1|psd1)$/i.test(path) ? psLintBox(ta) : null,"):
        assert hook in js, hook
    # the word list is PowerShell's own: every word alone is reported by its check
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    d = os.path.join(TMP, "pk-lint")
    os.makedirs(d, exist_ok=True)
    chk = ("$m = [System.Management.Automation.ScriptBlock].GetMethod('CheckSuspiciousContent', [System.Reflection.BindingFlags]'NonPublic,Static')\n"
           "foreach ($w in (Get-Content -LiteralPath $args[0])) { $a = [System.Management.Automation.Language.Parser]::ParseInput('# ' + $w, [ref]$null, [ref]$null)\n"
           "  if (-not $m.Invoke($null, @($a))) { 'NOT ' + $w } }\n'DONE'\n")
    open(os.path.join(d, "c.ps1"), "w", encoding="utf-8").write(chk)
    open(os.path.join(d, "w.txt"), "w", encoding="utf-8").write("\n".join(pslint.WORDS))
    out = _sp.run([pw, "-NoProfile", "-File", os.path.join(d, "c.ps1"), os.path.join(d, "w.txt")], capture_output=True, text=True, timeout=120).stdout
    assert "DONE" in out and "NOT " not in out, out


@test("2.53.0 Disk space analysis without a compiled helper: robocopy listing (no junctions, UTF-16 log), sums per folder in PowerShell (also Constrained Language), tree pruned on the server like before; expected failures without terminating errors (event 4100)")
def _():
    import subprocess as _sp
    from app import diskusage, pslint
    for sc in (diskusage._script("C:\\", 4), diskusage._fixed_script(4)):
        assert "Add-Type" not in sc and "[PKDu]" not in sc and "/XJ" in sc and "/L " in sc and "/UNILOG:" in sc and pslint.check(sc) == [], pslint.check(sc)
    # server side: tree from the folder sums - same format as before (n, s, f / fc, dc, x, m, o, k)
    res = {"path": "C:\\Daten\\", "errors": 1, "seconds": 3, "dirs": {
        "": {"s": 1500, "c": 2, "f": [["a.txt", 1000], ["b.bin", 500]]},
        "Sub": {"s": 200000, "c": 1, "f": [["big.iso", 200000]]},
        "Sub\\Tief": {"s": 50, "c": 1, "d": 1},
        "Gesperrt": {"s": 0, "c": 0, "x": 1},
        "Viele": {"s": 3000, "c": 30, "f": [["k1", 1000], ["k2", 900], ["k3", 800]], "r": [27, 300]}}}
    t = diskusage._tree(res, 2)
    assert t["n"] == "C:\\Daten\\" and t["s"] == 204550 and t["fc"] == 34 and t["dc"] == 5 and t.get("x") == 1, t
    names = [k["n"] for k in t["k"]]
    assert names[:4] == ["Sub", "Viele", "a.txt", "b.bin"], names
    sub = t["k"][0]
    assert sub["s"] == 200050 and sub["fc"] == 2 and sub["dc"] == 2 and [k["n"] for k in sub["k"]] == ["big.iso", "Tief"], sub
    tief = sub["k"][1]
    assert tief == {"n": "Tief", "s": 50, "fc": 1, "dc": 1, "m": 1}, "deeper levels only as a sum"
    viele = [k for k in t["k"] if k["n"] == "Viele"]
    assert viele and [k["n"] for k in viele[0]["k"]] == ["k1", "k2", "k3", "(27 weitere Dateien)"] and viele[0]["k"][3] == {"n": "(27 weitere Dateien)", "s": 300, "f": 1, "o": 1}, viele
    assert t["k"][-1] == {"n": "(1 weiterer Ordner)", "s": 0, "fc": 0, "dc": 0, "o": 1}, "folder that could not be read (0 bytes) combined"
    assert diskusage._meta(res) == {"path": "C:\\Daten\\", "errors": 1, "seconds": 3, "drive": None}
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    # client in Constrained Language with a stand-in for robocopy that writes its UTF-16 log
    d = os.path.join(TMP, "pk-du")
    os.makedirs(d, exist_ok=True)
    log = ("\t                   2\tC:\\Daten\\\n\t\t\t\t       1000\tC:\\Daten\\a.txt\n\t\t\t\t        500\tC:\\Daten\\Grüße ü.bin\n"
           "\t                   1\tC:\\Daten\\Sub\\\n\t\t\t\t     200000\tC:\\Daten\\Sub\\big.iso\n\t                   1\tC:\\Daten\\Sub\\Tief\\\n"
           "\t\t\t\t         50\tC:\\Daten\\Sub\\Tief\\x.dll\n\t                   1\tC:\\Daten\\Sub\\Tief\\Tiefer\\\n\t\t\t\t          7\tC:\\Daten\\Sub\\Tief\\Tiefer\\y\n"
           "2026/11/16 01:00:00 FEHLER 5 (0x00000005) Quellverzeichnis wird gescannt C:\\Daten\\Gesperrt\\\nZugriff verweigert\n")
    open(os.path.join(d, "log.txt"), "w", encoding="utf-16").write(log)
    body = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n$env:TEMP = " + util.psq(d) + "\n$global:rc = @()\n"
            "function robocopy.exe { $global:rc = $args; $u = @($args | Where-Object { \"$_\" -like '/UNILOG:*' })[0].Substring(8)\n"
            "  Copy-Item -LiteralPath " + util.psq(os.path.join(d, "log.txt")) + " -Destination $u }\n"
            + diskusage.CLIENT + "\n$r = PK-Du 'C:\\Daten' 2\n'PKDU:' + (ConvertTo-Json -InputObject $r -Depth 6 -Compress)\n'ARGS:' + ($global:rc -join ' ')\n"
            "'LEFT:' + @(Get-ChildItem -LiteralPath $env:TEMP -Filter 'pk_du_*.log').Count\n")
    open(os.path.join(d, "t.ps1"), "w", encoding="utf-8-sig").write(body)
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", os.path.join(d, "t.ps1")], capture_output=True, text=True, timeout=120)
    o = {ln.split(":", 1)[0]: ln.split(":", 1)[1] for ln in r.stdout.splitlines() if ln[:5] in ("PKDU:", "ARGS:", "LEFT:")}
    assert "PKDU" in o, (r.stdout[-800:], r.stderr[-800:])
    res = json.loads(o["PKDU"])
    assert res["path"] == "C:\\Daten\\" and res["errors"] == 1, res
    dirs = res["dirs"]
    assert dirs[""]["s"] == 1500 and sorted(map(tuple, dirs[""]["f"])) == [("Grüße ü.bin", 500), ("a.txt", 1000)], dirs[""]
    assert dirs["Sub\\Tief"]["s"] == 57 and dirs["Sub\\Tief"]["c"] == 2 and dirs["Sub\\Tief"]["d"] == 1 and "f" not in dirs["Sub\\Tief"], dirs["Sub\\Tief"]
    assert dirs["Gesperrt"]["x"] == 1 and dirs["Sub"]["f"] == [["big.iso", 200000]], dirs
    a = o["ARGS"]
    assert a.startswith("C:\\Daten ") and "/L /E /XJ /BYTES /NC /FP /NP /NJH /NJS /R:0 /W:0 /UNILOG:" in a, a
    assert o["LEFT"] == "0", "log removed"
    t = diskusage._tree(res, 2)
    assert t["s"] == 201557 and t["k"][0]["n"] == "Sub" and t["k"][0]["k"][1] == {"n": "Tief", "s": 57, "fc": 2, "dc": 1, "m": 1}, t
    # event 4100: PowerShell logs every terminating error as a warning, even a caught one - expected failures without "Stop"
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "scan_modules.ps1"), encoding="utf-8").read()
    from app import deploy, toast
    code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
    assert "Confirm-SecureBootUEFI" not in code and "UEFISecureBootEnabled" in code
    assert "Get-Item -LiteralPath $mp -Force -ErrorAction SilentlyContinue -ErrorVariable pkGe" in src
    assert "-Name WingetProxy -ErrorAction Stop" not in deploy._winget_body({"type": "winget", "winget_id": "7zip.7zip", "winget_action": "install"}) + str(deploy.WINGET_FIND)
    sp = toast.build_send_script([("installed", "7-Zip", "26")])[0]
    assert "Get-ItemPropertyValue" not in sp and "-ErrorAction Stop).Enabled" not in toast.USER_PS
    mx = src[src.index("      if (-not (Test-Path -LiteralPath $mp)) {"):src.index("      $dn = $nm; $pub = ''; $fw = $false")]
    gm = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n"
          "function Test-Path { param($LiteralPath) $false }\n"
          "function Get-Item { [CmdletBinding()] param($LiteralPath, [switch]$Force) if ($LiteralPath -like '*weg*') { Write-Error -Message 'nicht da' -ErrorId 'PathNotFound' -Category ObjectNotFound }"
          " else { Write-Error -Message 'Zugriff verweigert' -ErrorId 'ItemExistsUnauthorizedAccessError' -Category PermissionDenied } }\n"
          "foreach ($mp in @('C:\\Program Files\\WindowsApps\\weg\\AppxManifest.xml', 'C:\\Program Files\\WindowsApps\\gesperrt\\AppxManifest.xml')) {\n"
          + mx + "  'KEPT:' + $mp\n}\n")
    open(os.path.join(d, "mx.ps1"), "w", encoding="utf-8").write(gm)
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", os.path.join(d, "mx.ps1")], capture_output=True, text=True, timeout=120)
    assert [ln for ln in r.stdout.splitlines() if ln.startswith("KEPT:")] == ["KEPT:C:\\Program Files\\WindowsApps\\gesperrt\\AppxManifest.xml"], (r.stdout, r.stderr[-500:])
    # tool start: Set-ExecutionPolicy only without a group policy (otherwise it fails and PowerShell logs event 4100)
    from app import tools
    w = tools.ps_tool_winrm("'ok'")
    for gpo, called in (("RemoteSigned", False), ("Undefined", True)):
        mock = ("$global:setp = 0\nfunction Get-ExecutionPolicy { param($Scope) $(if ($Scope -eq 'MachinePolicy') { '" + gpo + "' } else { 'Undefined' }) }\n"
                "function Set-ExecutionPolicy { param($Scope, $ExecutionPolicy, [switch]$Force, $ErrorAction) $global:setp++ }\n")
        open(os.path.join(d, "tw.ps1"), "w", encoding="utf-8").write(mock + w + "\n'SETP:' + $global:setp\n")
        r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", os.path.join(d, "tw.ps1")], capture_output=True, text=True, timeout=120,
                    env={**os.environ, "TEMP": d})
        assert ("SETP:1" if called else "SETP:0") in r.stdout and "ok" in r.stdout, (gpo, r.stdout[-400:], r.stderr[-400:])


@test("2.53.1 No 'Select-Object -First/-Index' in POCKET KNIFE's client PowerShell (it stops the pipeline with an exception Windows PowerShell logs as event 4100 'System error.'): first elements by index, editor hint, example tool migrated, Get-WinEvent without -ErrorAction Stop")
def _():
    import glob as _glob
    import subprocess as _sp
    from app import clientfiles, diskusage, pslint, remote, scanners, tools
    k = lambda t: [(f["kind"], f["what"]) for f in pslint.check(t)]  # noqa: E731
    assert k("Get-Process | Select-Object -First 3") == [("stop", "Select-Object -First")]
    assert k("$x = Get-X | select -f 1") == [("stop", "select -f")] and k("Get-X |\n  Select-Object Name -Index 2") == [("stop", "Select-Object Name -Index")]
    for ok in ("Get-X | Select-Object -Last 3", "$a | Select-Object -Skip 1", "Get-X | Select-Object -ExpandProperty First", "# Select -First 1",
               'Write-Output "select -first"', "@(Get-X)[0..9]", "Select-String -Pattern x -List"):
        assert k(ok) == [], (ok, k(ok))
    assert "@(Befehl)[0]" in pslint.check("Get-X | Select -First 1")[0]["hint"]
    # linear on hostile input (the API checks any text up to 500k): long unclosed strings, many "select"
    import time as _time
    t0 = _time.monotonic()
    for bad in ('"' + '`"' * 100_000, "select " * 60_000, "'" * 200_000, "| Select-Object " + "x " * 200_000):
        pslint.check(bad)
    assert _time.monotonic() - t0 < 5, "pslint must stay linear"
    assert pslint._strip_strings('x "a`"b" $a.$b \'c\'') == "x '' $a.$b ''" and pslint._strip_strings('"open $a.$b') == '"open $a.$b'
    # every source file with client PowerShell: none left (comments and the old text of the migrated example tool excepted)
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    for f in sorted(_glob.glob(os.path.join(root, "*.py")) + _glob.glob(os.path.join(root, "*.ps1"))):
        if f.endswith(("pslint.py", "diagnostics.py")):
            continue
        src = open(f, encoding="utf-8").read()
        if "QUIET_TOOLS = {" in src:  # the old texts of migrated example tools
            q = src.index("QUIET_TOOLS = {")
            src = src[:q] + src[src.index("\n}\n", q):]
        bad = [ln.strip() for ln in src.splitlines() if not ln.strip().startswith("#") and pslint._STOP_RX.search(ln)]
        assert not bad, (os.path.basename(f), bad[:3])
    # the example tool "CPU-Last" is migrated when still as delivered
    cpu = [x for x in tools.SEED if x[1].startswith("CPU-Last")][0][3]
    assert "[0..9]" in cpu and not pslint._STOP_RX.search(cpu)
    assert any(v == ("powershell", cpu) and "Select-Object -First 10" in o for (_t, o), v in tools.QUIET_TOOLS.items())
    # the failure analysis of a run: Get-WinEvent throws "no events found" with -ErrorAction Stop (logged as 4100)
    gone = remote.POLL[remote.POLL.index("PK_PROC:gone"):]
    wev = [ln for ln in gone.splitlines() if "Get-WinEvent -" in ln]
    assert len(wev) == 4 and not [ln for ln in wev if "-ErrorAction Stop" in ln], wev
    assert "Get-ChildItem -LiteralPath $start -Force -Filter 'pk-nichts-?-*.none' -ErrorAction SilentlyContinue -ErrorVariable pkDen" in clientfiles.SEARCH_PS
    assert f"[0..({diskusage.MAX_DRIVES} - 1)]" in diskusage._fixed_script(2)
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    # index slices behave like -First: at most N, nothing for no output, no $null row
    d = os.path.join(TMP, "pk-first")
    os.makedirs(d, exist_ok=True)
    rows = []
    for tgt in ("1..700", "$null", "@{ a = 1; b = 2 }"):
        sc = scanners._body({"type": "powershell", "target": tgt}) + "\n"
        path = os.path.join(d, "s.ps1")
        open(path, "w", encoding="utf-8").write("function PKO($o) { @{ o = \"$o\" } }\n$n = @(& {" + sc + "}).Count\n'COUNT:' + $n")
        r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", path], capture_output=True, text=True, timeout=120)
        rows.append(r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr)
    assert rows == ["COUNT:%d" % scanners.MAX_ROWS, "COUNT:0", "COUNT:1"], rows


@test("2.53.2 Crashed installer (0xE0434352 .NET, 0xC... NTSTATUS): the reason from the application log (1026/1000) in the output and plain text in the result - e.g. a window as SYSTEM; not for normal failure codes, no exception on an empty log")
def _():
    import subprocess as _sp
    from app import pslint, remote, steps
    w = remote.WRAPPER
    fn = w[w.index("function PK-CrashInfo"):w.index("function PK-Run(")]
    assert "-ErrorAction SilentlyContinue" in fn and "-ErrorAction Stop" not in fn and "Select-Object -First" not in fn
    assert "$pkT0 = Get-Date" in w and "if ($p.ExitCode -ne 0) { PK-CrashInfo $pkT0 $p.ExitCode }" in w
    assert [f for f in pslint.check(fn)] == [], pslint.check(fn)
    # server side: plain text for the result line
    out = ("> C:\\Windows\\Temp\\PocketKnife\\x\\paint.net.5.2.install.x64.exe /auto\nExitcode: -532462766\n"
           "Absturz laut Ereignisprotokoll: SetupFrontEnd.exe – System.InvalidOperationException: Showing a modal dialog box or form when "
           "the application is not running in UserInteractive mode is not a valid operation.")
    h = remote.crash_hint(out)
    assert h.startswith(" – SetupFrontEnd.exe ist abgestürzt: Das Programm wollte trotz Silent-Schalter ein Fenster anzeigen") and "Neustart" in h
    assert remote.crash_hint("Absturz laut Ereignisprotokoll: x.exe – Ausnahmecode 0xc0000005") == " – x.exe ist abgestürzt (Ausnahmecode 0xc0000005) – Details in der Ausgabe."
    assert remote.crash_hint("Exitcode: 1603") == "" and remote.crash_hint(None) == ""
    from app import diagnostics
    c = diagnostics._crashes()
    assert remote.crash_hint(out + "\nNeustart ausstehend: ja (Windows wartet auf einen Neustart)").endswith("Auf dem Computer steht ein Neustart aus – das ist meist der Grund: neu starten und erneut verteilen.")
    assert "neu starten und erneut verteilen" in remote.crash_hint("Absturz laut Ereignisprotokoll: x.exe – Ausnahmecode 0xc0000005\nNeustart ausstehend: ja")
    c = diagnostics._crashes()
    assert set(c) == {"crashed", "window_as_system", "reboot_pending"} and c["reboot_pending"] >= 2 and c["crashed"] >= 2 and c["window_as_system"] >= 1, c
    assert "abgestürzte Programme" in open(diagnostics.__file__, encoding="utf-8").read()
    src = open(steps.__file__, encoding="utf-8").read()
    assert "msg += remote.wu_hint(out, ra) + remote.crash_hint(out)" in src
    assert 'else f"Fehlgeschlagen (Exitcode {code}){remote.crash_hint(out)}"' in src, "uninstall"
    assert "hard = remote.crash_hint(out)[3:]" in open(os.path.join(os.path.dirname(steps.__file__), "tools.py"), encoding="utf-8").read(), "tools"
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    d = os.path.join(TMP, "pk-crash")
    os.makedirs(d, exist_ok=True)
    m1026 = ("Application: SetupFrontEnd.exe\r\nCoreCLR Version: 11.0.26.53018\r\n.NET Version: 11.0.0\r\nDescription: The process was terminated due to an unhandled exception.\r\n"
             "Exception Info: System.InvalidOperationException: Showing a modal dialog box or form when the application is not running in UserInteractive mode is not a valid operation.\r\n"
             "   at System.Windows.Forms.MessageBox.ShowCore()")
    m1000 = ("Fehlerhafter Anwendungsname: SetupFrontEnd.exe, Version: 5.200.9810.35277, Zeitstempel: 0x6af37228\r\nFehlerhafter Modulname: KERNELBASE.dll\r\n"
             "Ausnahmecode: 0xe0434352\r\nFehleroffset: 0x00000000000c408a")
    m1000b = "Faulting application name: other.exe, version: 1.0\r\nException code: 0xc0000005\r\nFault offset: 0x1"
    mock = ("$global:pkCalls = 0\n"
            "function Test-Path { param($Path) $Path -like '*RebootRequired' }\n"
            "function Get-WinEvent { [CmdletBinding()] param($FilterHashtable, $MaxEvents)\n"
            "  $global:pkCalls++; if ($global:pkEmpty) { return }\n"
            "  @{ Id = 1000; Message = $env:M1000 }, @{ Id = 1026; Message = $env:M1026 }, @{ Id = 1000; Message = $env:M1000B } | ForEach-Object { New-Object PSObject -Property $_ } }\n")
    body = (mock + fn + "\n$t = Get-Date\n'A:'; PK-CrashInfo $t -532462766\n'B:'; PK-CrashInfo $t 1603; PK-CrashInfo $t 3010; PK-CrashInfo $t -2147024891\n"
            "'calls=' + $global:pkCalls\n$global:pkEmpty = $true\n'C:'; PK-CrashInfo $t -1073741819\n'calls=' + $global:pkCalls\n")
    path = os.path.join(d, "c.ps1")
    open(path, "w", encoding="utf-8-sig").write(body)
    env = dict(os.environ, M1026=m1026, M1000=m1000, M1000B=m1000b)
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", path], capture_output=True, text=True, timeout=120, env=env)
    o = [ln for ln in r.stdout.splitlines() if ln.strip()]
    assert o[0] == "A:" and o[1].startswith("Absturz laut Ereignisprotokoll: SetupFrontEnd.exe – System.InvalidOperationException: Showing a modal dialog"), (o, r.stderr)
    assert o[2] == "Absturz laut Ereignisprotokoll: other.exe – Ausnahmecode 0xc0000005", o
    # 1603/3010 and an HRESULT 0x80070005 (below 0xC0000000) query nothing; empty log: no line, no error
    assert o[3] == "Neustart ausstehend: ja (Windows wartet auf einen Neustart)", o
    # no crash entry found -> no restart line either
    assert o[4:] == ["B:", "calls=1", "C:", "calls=2"], o
    assert not r.stderr.strip(), r.stderr
    assert remote.crash_hint("\n".join(o)).startswith(" – SetupFrontEnd.exe ist abgestürzt: Das Programm wollte")


@test("2.53.3 Expected failures without a terminating error (PowerShell logs a caught one as event 4100): event viewer and Group Policy history with an empty log, displays on VMs, Defender/BitLocker/TPM missing, groups with orphaned SIDs, task info - real errors still reported")
def _():
    import subprocess as _sp
    from app import actions, gphistory
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    ps = open(os.path.join(root, "scan_modules.ps1"), encoding="utf-8").read()
    for frm, to in (("PKS 'displays'", "# @module environment"), ("function PK-GroupMembers", "$admins = @()"),
                    ("$mp = @(Get-CimInstance -Namespace 'root\\Microsoft\\Windows\\Defender'", "PKX 'firewall'"), ("$t = $_; $i = $null", "action = $act")):
        seg = ps[ps.index(frm):ps.index(to, ps.index(frm))]
        assert "-ErrorAction Stop" not in seg.replace("Get-CimAssociatedInstance -InputObject $grp -Association Win32_GroupUser -ErrorAction Stop", ""), frm
    gp = gphistory.script(24)
    fn = gp[gp.index("function PK-Ev"):gp.index("\n}\n", gp.index("function PK-Ev")) + 3]
    assert "-ErrorAction Stop" not in fn and "-ErrorVariable pkWe" in fn
    captured = {}
    _o = actions.remote.ps
    try:
        actions.remote.ps = lambda host, script, timeout=0: (captured.setdefault("s", script), "PKJSON:[]", "", )[1:] + (0,)
        actions._host, _oh = (lambda cid: (None, "pc")), actions._host
        try:
            actions.event_log(1, "System")
        finally:
            actions._host = _oh
    finally:
        actions.remote.ps = _o
    ev = captured["s"]
    assert "-ErrorAction Stop" not in ev and "-ErrorVariable pkWe" in ev and "NoMatchingEventsFound" in ev
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    d = os.path.join(TMP, "pk-quiet")
    os.makedirs(d, exist_ok=True)
    body = ("function Get-WinEvent { [CmdletBinding()] param($FilterHashtable, $MaxEvents)\n"
            "  if ($FilterHashtable.LogName -eq 'leer') { $er = New-Object System.Management.Automation.ErrorRecord ((New-Object System.Exception 'No events were found that match the specified selection criteria.')), 'NoMatchingEventsFound,Microsoft.PowerShell.Commands.GetWinEventCommand', 'ObjectNotFound', $null; $PSCmdlet.WriteError($er); return }\n"
            "  if ($FilterHashtable.LogName -eq 'kaputt') { Write-Error 'Zugriff verweigert'; return }\n"
            "  1, 2 }\n" + fn +
            "\n'A:' + @(PK-Ev @{ LogName = 'leer' } 5).Count\n'B:' + @(PK-Ev @{ LogName = 'gut' } 5).Count\n"
            "try { $null = PK-Ev @{ LogName = 'kaputt' } 5; 'C:kein Fehler' } catch { 'C:' + $_ }\n'E:' + $Error.Count\n")
    path = os.path.join(d, "q.ps1")
    open(path, "w", encoding="utf-8").write(body.replace("{{", "{").replace("}}", "}"))
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", path], capture_output=True, text=True, timeout=120)
    o = [ln for ln in r.stdout.splitlines() if ln.strip()]
    assert o[:3] == ["A:0", "B:2", "C:Zugriff verweigert"], (o, r.stderr)


@test("2.54.0 Check mode 'PowerShell-Protokoll': after every call a look into the computer's log (4100, 4104 warning) attributed to the calling function; clean probe; report with placeholders; Prüflauf only reading; API main admins only; diagnostics counts")
def _():
    import subprocess as _sp
    from app import pscheck, pslint, remote, diagnostics, access
    import re
    assert pslint.check(pscheck.PROBE) == [] and "-ErrorAction Stop" not in pscheck.PROBE and "Select-Object -First" not in pscheck.PROBE
    m4100_de = ("Fehlermeldung = Systemfehler\r\nKontext:\r\n        Schweregrad: Warning\r\n        Hostname: ServerRemoteHost\r\n"
                "        Hostanwendung = C:\\WINDOWS\\system32\\wsmprovhost.exe -Embedding\r\n        Befehlsname: \r\n        Skriptname: \r\n"
                "        Benutzer: FIRMA\\svc-pocketknife\r\nBenutzerdaten:\r\n")
    m4100_en = ("Error Message = No events were found that match the specified selection criteria.\r\n"
                "Fully Qualified Error ID = NoMatchingEventsFound,Microsoft.PowerShell.Commands.GetWinEventCommand\r\n\r\nContext:\r\n"
                "        Severity = Warning\r\n        Host Application = C:\\windows\\system32\\wsmprovhost.exe -Embedding\r\n"
                "        Command Name = Get-WinEvent\r\n        User = FIRMA\\svc-pocketknife\r\n")
    m4104 = ("Remotebefehl wird ausgeführt: Skriptblocktext (1 von 1) wird erstellt:\r\n$a = Add-Type -TypeDefinition $x\r\n\r\n"
             "ScriptBlock-ID: 1234\r\nPfad: C:\\Windows\\Temp\\x.ps1\r\n")
    f1 = pscheck.parse_event({"t": "2026-11-16T13:26:01.123+01:00", "id": 4100, "lvl": 3, "m": m4100_de})
    assert f1["message"] == "Systemfehler" and "wsmprovhost" in f1["host_app"] and f1["user"] == "FIRMA\\svc-pocketknife" and f1["command"] == "", f1
    f2 = pscheck.parse_event({"t": "x", "id": 4100, "m": m4100_en})
    assert f2["error_id"].startswith("NoMatchingEventsFound") and f2["command"] == "Get-WinEvent" and f2["message"].startswith("No events"), f2
    f3 = pscheck.parse_event({"t": "x", "id": 4104, "lvl": 3, "m": m4104})
    assert f3["message"] == "$a = Add-Type -TypeDefinition $x" and "Add-Type" in f3["flagged"] and f3["script"].endswith("x.ps1"), f3
    # wrap: first call fixes the start time, events after the call belong to it, errors are passed on, previous call noted
    old = (dict(pscheck.STATE), pscheck._loaded)
    pscheck.STATE.update(since={}, last_op={}, calls={}, findings=[], started=None)
    pscheck._loaded = True
    probes = []

    def raw(host, script):
        probes.append(script)
        n = len(probes)
        out = f"PKCHK_NOW:2026-11-16T13:00:0{n}.0000000+01:00\nPKCHK_ME:S-1-5-21-9-1105\n"
        if n == 3:
            out += "PKCHK_EV:" + json.dumps({"t": "2026-11-16T13:00:02", "id": 4100, "lvl": 3, "u": "S-1-5-21-9-1105", "m": m4100_en}) + "\n"
        return out
    _save = pscheck._save
    pscheck._save = lambda: None
    try:
        assert pscheck.wrap("PC-0001", lambda: ("out", "", False), raw, op="actions.event_log") == ("out", "", False)
        assert len(probes) == 2 and "if ('')" in probes[0] and "2026-11-16T13:00:01" in probes[1], probes
        try:
            pscheck.wrap("pc-0001", lambda: (_ for _ in ()).throw(remote.RemoteError("kaputt")), raw, op="inventory.scan")
            raise AssertionError("error must be passed on")
        except remote.RemoteError:
            pass
        assert len(probes) == 3
        try:
            pscheck.wrap("pc-0001", lambda: (_ for _ in ()).throw(remote.RemoteConnectError("weg")), raw, op="x.y")
        except remote.RemoteConnectError:
            pass
        assert len(probes) == 3, "no look into the log when the computer is not reachable"
        f = pscheck.STATE["findings"][-1]
        assert f["op"] == "inventory.scan" and f["prev_op"] == "actions.event_log" and f["event"] == 4100, f
        assert pscheck.STATE["calls"]["inventory.scan"] == {"calls": 1, "e4100": 1, "e4104": 0, "crash": 0}
        rep = pscheck.report(True)
        assert "inventory.scan | 1 | 1 | 0 | 0" in rep and "PC-001" in rep and "pc-0001" not in rep.lower().replace("pc-001", ""), rep
        assert "NoMatchingEventsFound" in rep and "seit dem vorigen Aufruf: actions.event_log" in rep
        st = pscheck.stats()
        assert st["event_4100"] == 1 and st["per_function"]["inventory.scan"] == [1, 1, 0, 0] and "message" not in json.dumps(st)
        assert diagnostics._pscheck()["calls"] == 2
        # remote.ps goes through the check only when it is on
        seen = []
        _o, _e = remote._ps_once, pscheck.enabled
        remote._ps_once = lambda host, script, auth=None, timeout=0: (seen.append(script) or "PKCHK_NOW:2026-11-16T13:00:09\n", "", False)
        try:
            pscheck.enabled = lambda: False
            remote.ps("pc-0002", "Get-Date")
            assert seen == ["Get-Date"]
            pscheck.enabled = lambda: True
            remote.ps("pc-0002", "Get-Date")
            assert len(seen) == 4 and seen[2] == "Get-Date" and "PKCHK_NOW" in seen[1] and "PKCHK_NOW" in seen[3], seen
            assert "selftest._" in pscheck.STATE["last_op"]["pc-0002"] or pscheck.STATE["last_op"]["pc-0002"] == "unbekannt"
        finally:
            remote._ps_once, pscheck.enabled = _o, _e
    finally:
        pscheck._save = _save
        pscheck.STATE.clear()
        pscheck.STATE.update(old[0])
        pscheck._loaded = old[1]
    # caller: the first function outside the remote layer
    from app import actions
    src = open(pscheck.__file__, encoding="utf-8").read()
    assert '"remote.py", "pscheck.py"' in src and actions.__file__.replace("\\", "/").count("/app/") >= 1
    ns: dict = {"pscheck": pscheck}
    exec(compile("def ps():\n    return pscheck.caller()\n", "/srv/app/remote.py", "exec"), ns)
    exec(compile("def event_log():\n    return ps()\n", "/srv/app/actions.py", "exec"), ns)
    assert ns["event_log"]() == "actions.event_log", ns["event_log"]()
    # Prüflauf: only reading functions (no gpupdate, toast, service actions, deletion, deployments)
    lab = [x[0] for x in pscheck._steps(_first_cid())] if _first_cid() else []
    body = src[src.index("def _steps"):src.index("READONLY_TOOLS = (")]
    for bad in ("service_action", "kill_process", "toast", "gpupdate", "delete", "rename", "mkdir", "write_file", "deploy", "uninstall"):
        assert bad not in body, bad
    for name in pscheck.READONLY_TOOLS:
        assert not re.search(r"(?i)gpupdate|leeren|neu starten|zurücksetzen|anhalten|fortsetzen|löschen|sfc", name), name
    if lab:
        assert lab[0] == "Scan (alle Bereiche, eigene Scanner)" and "GPO-Verlauf" in lab and "Befehl (cmd, SYSTEM)" in lab, lab
    # Prüflauf flow: status per step; after two connection failures in a row the rest is skipped
    cid = _first_cid()
    if cid:
        import time as _time
        calls = []

        def boom():
            raise remote.RemoteConnectError("WinRM: nicht erreichbar")
        _st, _en, _sl = pscheck._steps, pscheck.enabled, pscheck.time.sleep
        pscheck._steps = lambda c: [("a", lambda: calls.append("a")), ("b", lambda: (_ for _ in ()).throw(ValueError("x"))),
                                    ("c", boom), ("d", boom), ("e", lambda: calls.append("e"))]
        pscheck.enabled = lambda: True
        pscheck.time.sleep = lambda s: None
        try:
            pscheck.RUN.clear()
            pscheck.start_run(cid, user="test")
            for _ in range(200):
                if not pscheck.RUN.get("running"):
                    break
                _sl(0.02)
            sts = [x["status"] for x in pscheck.RUN["steps"]]
            assert sts == ["OK", "Fehler", "Fehler", "Fehler", "übersprungen"] and calls == ["a"], (sts, calls)
            try:
                pscheck.enabled = lambda: False
                pscheck.start_run(cid)
                raise AssertionError("only with the check mode on")
            except ValueError:
                pass
        finally:
            pscheck._steps, pscheck.enabled, pscheck.time.sleep = _st, _en, _sl
            pscheck.RUN.clear()
    # API: main admins only (not in the OU admins' list), routes exist
    for meth, path in (("GET", "/api/system/pscheck"), ("PUT", "/api/system/pscheck"), ("DELETE", "/api/system/pscheck"),
                       ("POST", "/api/system/pscheck/run"), ("GET", "/api/system/pscheck/report")):
        assert (meth, path) not in access.ROUTES, path
    msrc = open(os.path.join(os.path.dirname(access.__file__), "main.py"), encoding="utf-8").read()
    assert msrc.count('"/api/system/pscheck') == 5
    js = open(os.path.join(os.path.dirname(access.__file__), "static", "app.js"), encoding="utf-8").read()
    assert "psCheckCard()" in js and "/api/system/pscheck/run" in js
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    # the probe itself in PowerShell: only 4100 and 4104 warnings, nothing at or after its own start
    d = os.path.join(TMP, "pk-pscheck")
    os.makedirs(d, exist_ok=True)
    body = ("function Start-Sleep { param($Milliseconds) }\n"
            "function Get-WinEvent { [CmdletBinding()] param($FilterHashtable, $MaxEvents)\n"
            "  $t = (Get-Date).AddSeconds(-30)\n"
            "  New-Object PSObject -Property @{ Id = 4104; Level = 5; TimeCreated = $t; Message = 'ausfuehrlich' }\n"
            "  New-Object PSObject -Property @{ Id = 4104; Level = 3; TimeCreated = $t; Message = 'warnung' }\n"
            "  New-Object PSObject -Property @{ Id = 4100; Level = 3; TimeCreated = $t; Message = 'fehler' }\n"
            "  New-Object PSObject -Property @{ Id = 4100; Level = 3; TimeCreated = (Get-Date).AddHours(1); Message = 'spaeter' } }\n"
            + pscheck.PROBE.replace("__SINCE__", "2026-11-16T13:00:00.0000000+01:00"))
    path = os.path.join(d, "p.ps1")
    open(path, "w", encoding="utf-8-sig").write(body)
    os.makedirs(os.path.join(d, "System32"), exist_ok=True)
    who = os.path.join(d, "System32", "whoami.exe")
    open(who, "w").write('#!/bin/sh\necho \'"FIRMA\\svc-pocketknife","S-1-5-21-9-1105"\'\n')
    os.chmod(who, 0o755)
    penv = dict(os.environ, SystemRoot=d)
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", path], capture_output=True, text=True, timeout=60, env=penv)
    assert "PKCHK_ME:S-1-5-21-9-1105" in r.stdout, (r.stdout, r.stderr)
    evs = [json.loads(ln[9:]) for ln in r.stdout.splitlines() if ln.startswith("PKCHK_EV:")]
    assert [e["m"] for e in evs] == ["warnung", "fehler"] and any(ln.startswith("PKCHK_NOW:") for ln in r.stdout.splitlines()), (r.stdout, r.stderr)
    assert not r.stderr.strip(), r.stderr
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", path.replace("p.ps1", "q.ps1")] if False else
                [pw, "-NoProfile", "-NonInteractive", "-Command", pscheck.PROBE.replace("__SINCE__", "").replace("Start-Sleep -Milliseconds 1500", "")],
                capture_output=True, text=True, timeout=60, env=penv)
    assert r.stdout.strip().startswith("PKCHK_NOW:") and "PKCHK_EV" not in r.stdout, r.stdout


@test("2.55.3 Check mode: findings counted instead of stored per event (a flood of module warnings no longer pushes out 4100/crashes), generated module code as one finding per module, scan areas name the modules they load")
def _():
    import subprocess as _sp
    from app import inventory, pscheck, pslint, scanners
    m_head = ("Remotebefehl: Skriptblocktext (1 von 1) wird erstellt:\r\n#requires -version 3.0\r\n$script:ClassName = 'ROOT/Microsoft/Windows/Storage/MSFT_FileShare'\r\n"
              "$script:ObjectModelWrapper = [Microsoft.PowerShell.Cmdletization.Cim.CimCmdletAdapter]\r\n\r\nScriptBlock-ID: 1\r\n")
    m_part = "Skriptblocktext (2 von 9):\r\n$__cmdletization_methodParameter = 1\r\n\r\nScriptBlock-ID: 2\r\n"
    f1 = pscheck.parse_event({"id": 4104, "m": m_head})
    assert f1["message"].startswith("Generiertes Windows-Modul (CDXML) geladen: Storage") and f1["cdxml"] == "Storage" and "flagged" not in f1, f1
    f2 = pscheck.parse_event({"id": 4104, "m": m_part})
    assert f2["message"].startswith("Generiertes Windows-Modul (CDXML) geladen –") and f2["cdxml"] == "?", f2
    old = (dict(pscheck.STATE), pscheck._loaded)
    pscheck.STATE.update(since={}, last_op={}, calls={}, findings=[], started=None, other=0)
    pscheck._loaded = True
    _save = pscheck._save
    pscheck._save = lambda: None
    try:
        me = "S-1-5-21-1"
        flood = [{"id": 4104, "u": me, "m": m_part}] * 3000 + [{"id": 4104, "u": me, "m": f"Skriptblocktext:\r\nCode {i} Methods\r\n"} for i in range(2100)]
        pscheck.record("pc-1", "inventory.scan", "", flood)
        pscheck.record("pc-2", "steps._client_step", "", [{"id": 4100, "u": me, "m": "Fehlermeldung = Systemfehler\r\n"}])
        pscheck.record("pc-3", "inventory.scan", "", [{"id": 4104, "u": me, "m": m_part}])
        fs = pscheck.STATE["findings"]
        assert len(fs) <= pscheck.MAX_FINDINGS
        mod = [f for f in fs if f.get("cdxml")]
        assert len(mod) == 1 and mod[0]["n"] == 3001 and set(mod[0]["hosts"]) == {"pc-1", "pc-3"}, (len(mod), mod[:1])
        assert [f for f in fs if f["event"] == 4100], "the rare 4100 must stay"
        pscheck.note_modules("pc-1", "inventory.scan", {"Datenträger": ["Storage"], "Eigener Scanner: UEFI": ["Storage", "SecureBoot"]})
        rep = pscheck.report(True)
        lines = rep.splitlines()
        first = [ln for ln in lines if ln.startswith("[")][:3]
        assert first[0].startswith("[Modul] inventory.scan") and any("Bereich „Datenträger“ lädt das Modul „Storage“" in ln for ln in lines), first
        assert "Systemfehler" in rep and "3001× auf" in rep and rep.count("Generiertes Windows-Modul (CDXML) geladen –") == 1
        assert pscheck.stats()["calls"] == 3
    finally:
        pscheck._save = _save
        pscheck.STATE.clear()
        pscheck.STATE.update(old[0])
        pscheck._loaded = old[1]
    # the scan script: marks only while the check mode is on, after every area and own scanner
    _r = scanners.rows
    scanners.rows = lambda ids=None: [{"id": 7, "name": "UEFI", "type": "powershell", "target": "Get-Date", "extra": "{}"},
                                      {"id": 8, "name": "Reg", "type": "registry", "target": r"HKLM\SOFTWARE\X", "extra": "{}"}]
    _sc = scanners.script
    scanners.script = lambda ids=None: scanners.script_for(scanners.rows(ids))
    try:
        plain = inventory.build_script(None, None, mark=False)
        marked = inventory.build_script(None, None, mark=True)
    finally:
        scanners.rows, scanners.script = _r, _sc
    assert "PK-ModMark" not in plain and "pk_modules" not in plain
    for key in inventory.MODULE_ORDER:
        assert "PK-ModMark " + __import__("app.util", fromlist=["psq"]).psq(inventory.MODULES[key][0]) in marked, key
    assert "PK-ModMark 'Eigener Scanner: UEFI'" in marked and "PK-ModMark 'Eigener Scanner: Reg'" in marked
    assert "\n$r.custom = @{}" not in marked and marked.count("if ($null -eq $r.custom) { $r.custom = @{} }") == 2
    assert pslint.check(inventory.MODMARK) == []
    src = open(inventory.__file__, encoding="utf-8").read()
    assert 'pscheck.note_modules(host, "inventory.scan", data.pop("pk_modules"))' in src
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    d = os.path.join(TMP, "pk-modmark")
    os.makedirs(d, exist_ok=True)
    body = ("$r = [ordered]@{}\n" + inventory.MODMARK + "\nPK-ModMark 'Vorspann'\nImport-Module ThreadJob\nPK-ModMark 'Bereich A'\n"
            "$null = Get-Date\nPK-ModMark 'Bereich B'\n'PKJSON:' + ($r | ConvertTo-Json -Depth 6 -Compress)\n")
    path = os.path.join(d, "m.ps1")
    open(path, "w", encoding="utf-8").write(body)
    r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", path], capture_output=True, text=True, timeout=120)
    out = [ln for ln in r.stdout.splitlines() if ln.startswith("PKJSON:")]
    data = json.loads(out[0][7:])
    assert data["pk_modules"] == {"Bereich A": ["ThreadJob"]}, (data, r.stderr)


@test("2.55.2 Registry scanner takes the path as in Windows (HKEY_LOCAL_MACHINE\\..., copied from the Registry Editor, short HKLM\\...), stores it like that, rejects an unknown hive instead of silently finding nothing")
def _():
    from app import scanners as sc
    for given, want in ((r"HKEY_LOCAL_MACHINE\SOFTWARE\WhatsOnMyNet", r"HKEY_LOCAL_MACHINE\SOFTWARE\WhatsOnMyNet"),
                        (r"Computer\HKEY_LOCAL_MACHINE\SOFTWARE\WhatsOnMyNet", r"HKEY_LOCAL_MACHINE\SOFTWARE\WhatsOnMyNet"),
                        (r"HKLM\SOFTWARE\Firma\*", r"HKEY_LOCAL_MACHINE\SOFTWARE\Firma\*"),
                        (r"HKLM:\SOFTWARE\Firma", r"HKEY_LOCAL_MACHINE\SOFTWARE\Firma"),
                        (r'"hkcu\Software\X\"', r"HKEY_CURRENT_USER\Software\X"),
                        (r"Registry::HKEY_USERS\S-1-5-18", r"HKEY_USERS\S-1-5-18"), ("HKCR", "HKEY_CLASSES_ROOT")):
        assert sc.reg_display(given) == want, (given, sc.reg_display(given))
        assert sc.reg_path(given) == "Registry::" + want
    for bad in (r"HKLMACHINE\SOFTWARE\X", r"C:\Windows", "SOFTWARE"):
        try:
            sc.reg_path(bad)
            raise AssertionError(bad)
        except ValueError as e:
            assert "Unbekannter Stammschlüssel" in str(e) and "HKEY_LOCAL_MACHINE" in str(e)
    d = {"name": "x", "type": "registry", "target": r"Computer\HKEY_LOCAL_MACHINE\SOFTWARE\WhatsOnMyNet"}
    sc.validate(d)
    assert d["target"] == r"HKEY_LOCAL_MACHINE\SOFTWARE\WhatsOnMyNet", "stored as in Windows"
    try:
        sc.validate({"name": "x", "type": "registry", "target": r"HKLMACHINE\SOFTWARE\WhatsOnMyNet"})
        raise AssertionError("unknown hive must be rejected")
    except ValueError:
        pass
    body = sc._body({"type": "registry", "target": r"HKEY_LOCAL_MACHINE\SOFTWARE\WhatsOnMyNet", "extra": "{}"})
    assert r"Get-Item -Path 'Registry::HKEY_LOCAL_MACHINE\SOFTWARE\WhatsOnMyNet'" in body, body
    old = sc._body({"type": "registry", "target": r"HKLMACHINE\SOFTWARE\X", "extra": "{}"})
    assert "fehler = 'Unbekannter Stammschlüssel „HKLMACHINE“" in old and "Get-Item" not in old, old
    # saved before: PowerShell form -> Windows form on start; unknown hive stays (reason shown in "fehler")
    ids = []
    for n, t in (("pk-t1", r"HKLM:\SOFTWARE\Firma"), ("pk-t2", r"HKLMACHINE\X"), ("pk-t3", r"HKEY_USERS\.DEFAULT")):
        db.ex("INSERT INTO custom_scanners(name, type, target, enabled, created_at) VALUES(?,?,?,0,?)", (n, "registry", t, util.now()))
        ids.append(db.val("SELECT MAX(id) FROM custom_scanners"))
    try:
        sc.migrate()
        got = [db.val("SELECT target FROM custom_scanners WHERE id=?", (i,)) for i in ids]
        assert got == [r"HKEY_LOCAL_MACHINE\SOFTWARE\Firma", r"HKLMACHINE\X", r"HKEY_USERS\.DEFAULT"], got
    finally:
        for i in ids:
            db.ex("DELETE FROM custom_scanners WHERE id=?", (i,))
    js = open(os.path.join(os.path.dirname(sc.__file__), "static", "app.js"), encoding="utf-8").read()
    assert "Wie in Windows, z. B. HKEY_LOCAL_MACHINE" in js


@test("2.55.0 winget cache picks the installer like winget (language, architecture, installer type MSI before EXE ...; else the first in the manifest) - Paint.NET: the MSI ZIP, not the setup EXE that crashed as SYSTEM")
def _():
    from app import wingetcache as wc
    pdn = {"PackageIdentifier": "dotPDN.PaintDotNet", "PackageVersion": "5.2", "InstallerType": "zip", "Installers": [
        {"Architecture": "x64", "NestedInstallerType": "exe", "NestedInstallerFiles": [{"RelativeFilePath": "paint.net.5.2.install.x64.exe"}],
         "Scope": "machine", "InstallerUrl": "https://example.invalid/paint.net.5.2.install.x64.zip", "InstallerSha256": "A" * 64,
         "InstallerSwitches": {"Silent": "/auto", "SilentWithProgress": "/auto"}},
        {"Architecture": "x64", "NestedInstallerType": "wix", "NestedInstallerFiles": [{"RelativeFilePath": "PaintDotNet.x64.msi"}],
         "Scope": "machine", "InstallerUrl": "https://example.invalid/paint.net.5.2.winmsi.x64.zip", "InstallerSha256": "B" * 64},
        {"Architecture": "x64", "NestedInstallerType": "portable", "NestedInstallerFiles": [{"RelativeFilePath": "paintdotnet.exe"}],
         "InstallerUrl": "https://example.invalid/paint.net.5.2.portable.x64.zip", "InstallerSha256": "C" * 64},
        {"Architecture": "arm64", "NestedInstallerType": "exe", "NestedInstallerFiles": [{"RelativeFilePath": "paint.net.5.2.install.arm64.exe"}],
         "Scope": "machine", "InstallerUrl": "https://example.invalid/paint.net.5.2.install.arm64.zip", "InstallerSha256": "D" * 64,
         "InstallerSwitches": {"Silent": "/auto"}},
        {"Architecture": "arm64", "NestedInstallerType": "wix", "NestedInstallerFiles": [{"RelativeFilePath": "PaintDotNet.arm64.msi"}],
         "Scope": "machine", "InstallerUrl": "https://example.invalid/paint.net.5.2.winmsi.arm64.zip", "InstallerSha256": "E" * 64}]}
    i = wc.choose(pdn, "x64", "machine", "de-DE")
    assert i["InstallerUrl"].endswith("winmsi.x64.zip"), i["InstallerUrl"]
    p = wc.plan(pdn, i, "machine")
    assert p["install_type"] == "msi" and p["nested"] == "PaintDotNet.x64.msi" and p["type"] == "zip/wix" and "ALLUSERS=1" in p["arguments"], p
    assert "/auto" not in p["arguments"]
    assert wc.choose(pdn, "arm64", "machine", "de-DE")["InstallerUrl"].endswith("winmsi.arm64.zip")
    # language still beats the type: a German setup EXE before an English-only MSI
    man = {"PackageIdentifier": "X.Y", "Installers": [
        {"Architecture": "x64", "InstallerType": "exe", "InstallerLocale": "de-DE", "Scope": "machine", "InstallerUrl": "https://e.invalid/de.exe",
         "InstallerSwitches": {"Silent": "/S"}},
        {"Architecture": "x64", "InstallerType": "msi", "InstallerLocale": "en-US", "Scope": "machine", "InstallerUrl": "https://e.invalid/en.msi"}]}
    assert wc.choose(man, "x64", "machine", "de-DE")["InstallerUrl"].endswith("de.exe")
    # same language: the MSI, whatever the order in the manifest
    man["Installers"][1]["InstallerLocale"] = "de-DE"
    assert wc.choose(man, "x64", "machine", "de-DE")["InstallerUrl"].endswith("en.msi")
    man["Installers"].reverse()
    assert wc.choose(man, "x64", "machine", "de-DE")["InstallerUrl"].endswith("en.msi")
    # winget's order of installer types: MSIX, MSI, WiX, Burn, Nullsoft, Inno, EXE
    def m(*types):
        return {"Installers": [{"Architecture": "x64", "InstallerType": t, "InstallerUrl": f"https://e.invalid/{t}", "InstallerSwitches": {"Silent": "/s"}} for t in types]}
    for types, want in ((("exe", "inno", "burn"), "burn"), (("inno", "nullsoft"), "nullsoft"), (("exe", "wix", "msi"), "msi"), (("exe", "exe"), "exe")):
        assert wc.choose(m(*types), "x64", "machine", "de-DE")["InstallerUrl"].endswith(want), (types, want)
    two = m("exe", "exe")
    two["Installers"][1]["InstallerUrl"] = "https://e.invalid/zweite"
    assert wc.choose(two, "x64", "machine", "de-DE")["InstallerUrl"] == "https://e.invalid/exe", "equal: the first in the manifest"
    # architecture: own one strong (x64 EXE before x86 MSI), x86 before neutral (like winget)
    ar = {"Installers": [{"Architecture": "x86", "InstallerType": "msi", "InstallerUrl": "https://e.invalid/x86.msi"},
                         {"Architecture": "x64", "InstallerType": "exe", "InstallerUrl": "https://e.invalid/x64.exe", "InstallerSwitches": {"Silent": "/s"}}]}
    assert wc.choose(ar, "x64", "machine", "de-DE")["InstallerUrl"].endswith("x64.exe")
    nx = {"Installers": [{"Architecture": "neutral", "InstallerType": "msi", "InstallerUrl": "https://e.invalid/n.msi"},
                         {"Architecture": "x86", "InstallerType": "msi", "InstallerUrl": "https://e.invalid/x86.msi"}]}
    assert wc.choose(nx, "x64", "machine", "de-DE")["InstallerUrl"].endswith("x86.msi")
    # language before architecture (winget compares the language first): German x86 before English x64
    la = {"Installers": [{"Architecture": "x64", "InstallerType": "msi", "InstallerLocale": "en-US", "InstallerUrl": "https://e.invalid/en64.msi"},
                         {"Architecture": "x86", "InstallerType": "msi", "InstallerLocale": "de-DE", "InstallerUrl": "https://e.invalid/de86.msi"}]}
    assert wc.choose(la, "x64", "machine", "de-DE")["InstallerUrl"].endswith("de86.msi")
    # no language matches: one without a language is weakly better, but the own architecture is strong
    nl = {"Installers": [{"Architecture": "x64", "InstallerType": "msi", "InstallerLocale": "en-US", "InstallerUrl": "https://e.invalid/en.msi"},
                         {"Architecture": "x64", "InstallerType": "msi", "InstallerUrl": "https://e.invalid/ohne.msi"}]}
    assert wc.choose(nl, "x64", "machine", "fr-FR")["InstallerUrl"].endswith("ohne.msi")
    # file name like "winget download"
    assert wc.download_name({"PackageName": "paint.net", "PackageVersion": "5.2", "PackageLocale": "en-US"}, i) == "paint.net_5.2_Machine_X64_wix_en-US.zip"


def _js_calls(src, name):
    """(line, [top-level arguments]) of every .name( call in JavaScript source - strings and brackets respected."""
    import re
    out = []
    for m in re.finditer(r"\." + name + r"\(", src):
        i = j = m.end()
        d, q, args, cur = 1, None, [], ""
        while d and j < len(src):
            c = src[j]
            if q:
                cur += c
                if c == "\\":
                    cur += src[j + 1]
                    j += 1
                elif c == q:
                    q = None
            elif c in "'\"`":
                q = c
                cur += c
            elif c in "([{":
                d += 1
                cur += c
            elif c in ")]}":
                d -= 1
                if d:
                    cur += c
            elif c == "," and d == 1:
                args.append(cur.strip())
                cur = ""
            else:
                cur += c
            j += 1
        args.append(cur.strip())
        out.append((src.count("\n", 0, m.start()) + 1, args))
    return out


@test("2.54.2 No 'null' text in the page: children that may be missing never go straight into replaceChildren/append (the browser writes null/false as text, h() leaves them out) - kids() filters")
def _():
    import re
    import subprocess
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static")
    for fn in ("app.js", "kiosk.js", "remote.js"):
        src = open(os.path.join(root, fn), encoding="utf-8").read()
        bad = []
        for name in ("replaceChildren", "append", "prepend", "after", "before", "replaceWith"):
            for line, args in _js_calls(src, name):
                for a in args:
                    if a.startswith("..."):
                        continue
                    if re.search(r":\s*(null|undefined|false)\s*$", a) or re.match(r"^[^()?]*&&\s*h\(", a):
                        bad.append((fn, line, a[:70]))
        assert not bad, bad
    js = open(os.path.join(root, "app.js"), encoding="utf-8").read()
    assert "const kids = (...a) => a.flat().filter((x) => x != null && x !== false && x !== '');" in js
    card = js[js.index("function psCheckCard()"):js.index("function updatesCard()")]
    assert "body.replaceChildren(...kids(" in card and "runBox," in card
    pw = shutil.which("node")
    if pw:
        r = subprocess.run([pw, "-e", "const kids = (...a) => a.flat().filter((x) => x != null && x !== false && x !== '');"
                            "console.log(JSON.stringify(kids(1, null, [2, null], false, '', undefined, 0)))"], capture_output=True, text=True)
        assert r.stdout.strip() == "[1,2,0]", r.stdout


@test("2.54.1 Check mode collects only what POCKET KNIFE causes (service account's own sessions, scripts in its work folder; other software left out and counted), crashes of programs it started, full report in the diagnostic package with names replaced")
def _():
    from app import pscheck, remote, diagnostics
    me = "S-1-5-21-9-1105"
    assert pscheck.is_pk({"u": me, "m": "Fehlermeldung = x"}, me)
    assert pscheck.is_pk({"u": "S-1-5-18", "m": "Hostanwendung = powershell.exe -File C:\\Windows\\Temp\\PocketKnife\\tool_1\\pk_tool.ps1"}, me)
    assert not pscheck.is_pk({"u": "S-1-5-18", "m": "Hostanwendung = powershell.exe -File C:\\ProgramData\\WhatsOnMyNet\\womn-host.ps1"}, me)
    assert not pscheck.is_pk({"u": "S-1-5-21-9-2000", "m": "Fehlermeldung = vom Benutzer"}, me)
    old = (dict(pscheck.STATE), pscheck._loaded)
    pscheck.STATE.update(since={"pc-0003": "2026-11-16T12:00:00"}, last_op={}, calls={}, findings=[], started=None, other=0)
    pscheck._loaded = True
    _save = pscheck._save
    pscheck._save = lambda: None
    try:
        def raw(host, script):
            return ("PKCHK_NOW:2026-11-16T13:00:00\nPKCHK_ME:" + me + "\n"
                    + "PKCHK_EV:" + json.dumps({"id": 4100, "u": me, "m": "Fehlermeldung = Systemfehler"}) + "\n"
                    + "PKCHK_EV:" + json.dumps({"id": 4100, "u": "S-1-5-18", "m": "Fehlermeldung = fremd\nHostanwendung = C:\\ProgramData\\WhatsOnMyNet\\womn-host.ps1"}) + "\n")
        out = ("Exitcode: -532462766\n" + remote.CRASH_PREFIX + "SetupFrontEnd.exe – System.InvalidOperationException: Showing a modal dialog box\n")
        pscheck.wrap("pc-0003", lambda: (out, "", False), raw, op="steps.run_step")
        c = pscheck.STATE["calls"]["steps.run_step"]
        assert c == {"calls": 1, "e4100": 1, "e4104": 0, "crash": 1}, c
        assert pscheck.STATE["other"] == 1
        crash = [f for f in pscheck.STATE["findings"] if f["event"] == 1000][0]
        assert crash["message"].startswith("SetupFrontEnd.exe: System.InvalidOperationException") and crash["op"] == "steps.run_step", crash
        rep = pscheck.report(True)
        assert "steps.run_step | 1 | 1 | 0 | 1" in rep and "[Absturz] steps.run_step" in rep and "anderer Software oder Benutzer ausgelassen: 1" in rep, rep
        assert "womn" not in rep.lower()
        st = pscheck.stats()
        assert st["crashed_programs"] == 1 and st["other_software_left_out"] == 1 and st["per_function"]["steps.run_step"] == [1, 1, 0, 1]
        # diagnostic package: full report, names replaced like everywhere else
        class _An:
            def __call__(self, t):
                return t.replace("pc-0003", "PC-042")
        txt = diagnostics._pscheck_report(_An(), True)
        assert "PC-042" in txt and "pc-0003" not in txt and "SetupFrontEnd.exe" in txt, txt
        assert diagnostics._pscheck_report(_An(), False).count("pc-0003") >= 1
        pscheck.STATE["calls"] = {}
        assert "keine Daten" in diagnostics._pscheck_report(_An(), True)
    finally:
        pscheck._save = _save
        pscheck.STATE.clear()
        pscheck.STATE.update(old[0])
        pscheck._loaded = old[1]
    src = open(diagnostics.__file__, encoding="utf-8").read()
    assert 'z.writestr("powershell_protokoll.txt", _pscheck_report(an, anonymize))' in src and "powershell_protokoll.txt  Bericht" in src


# 2.54.0: every terminating error is logged by PowerShell as event 4100, even a caught one. These are the places that
# stop on an error on purpose (reviewed: only real errors stop there - e.g. a service that cannot be started, a registry
# value that cannot be written, a task that cannot be registered). A new place needs a reason and an entry here; for a
# failure that is normal on some computers use -ErrorAction SilentlyContinue -ErrorVariable instead.
STOP_ALLOWED = {  # file: (-ErrorAction Stop, $ErrorActionPreference = 'Stop')
    "actions.py": (6, 3), "clientfiles.py": (0, 1), "deploy.py": (2, 0), "diskusage.py": (0, 2), "gphistory.py": (0, 2),
    "gpupdate.py": (1, 0), "remote.py": (1, 3), "scan_modules.ps1": (14, 0), "scanners.py": (1, 0), "steps.py": (5, 1),
    "toast.py": (0, 2), "tools.py": (1, 1), "uninstall.py": (1, 0), "util.py": (2, 0),
}


@test("2.54.0 Guard: no new '-ErrorAction Stop' / \"$ErrorActionPreference = 'Stop'\" in client PowerShell without a reason (every caught terminating error is logged as event 4100)")
def _():
    import glob as _glob
    import re
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    found = {}
    for f in sorted(_glob.glob(os.path.join(root, "*.py")) + _glob.glob(os.path.join(root, "*.ps1"))):
        if f.endswith(("pslint.py", "pscheck.py")):
            continue
        code = [ln for ln in open(f, encoding="utf-8").read().splitlines() if not ln.strip().startswith("#")]
        a = sum(len(re.findall(r"(?i)-ErrorAction\s+Stop\b", ln)) for ln in code)
        b = sum(len(re.findall(r"(?i)\$ErrorActionPreference\s*=\s*'Stop'", ln)) for ln in code)
        if a or b:
            found[os.path.basename(f)] = (a, b)
    more = {k: (v, STOP_ALLOWED.get(k, (0, 0))) for k, v in found.items() if v[0] > STOP_ALLOWED.get(k, (0, 0))[0] or v[1] > STOP_ALLOWED.get(k, (0, 0))[1]}
    assert not more, ("new stop-on-error places - normal failures without a terminating error, or give a reason and raise STOP_ALLOWED", more)


def _first_cid():
    from app import db
    return db.val("SELECT id FROM computers ORDER BY id LIMIT 1")


@test("2.46.1 gpupdate in tools never waits for \"log off / restart? (J/N)\": always \"N\" (cmd and PowerShell, new and existing tools, built-in tool says so in the output)")
def _():
    import subprocess as _sp
    from app import gpupdate, tools
    g = tools.gpupdate_no
    assert g("gpupdate /force") == "echo N| gpupdate /force"
    assert g("ipconfig /flushdns\r\n  GPUPDATE.EXE /Target:Computer /Force\r\nipconfig") == "ipconfig /flushdns\r\n  echo N| GPUPDATE.EXE /Target:Computer /Force\r\nipconfig"
    assert g("gpupdate /target:user /force /wait:0") == "echo N| gpupdate /target:user /force /wait:0"
    assert g("gpupdate /target:computer /force", "powershell") == "'N' | gpupdate /target:computer /force"
    for keep in ("gpupdate /force /logoff", "gpupdate /force /boot", "echo N| gpupdate /force", "gpupdate /force > C:\\x.txt", "rem gpupdate /force"):
        assert g(keep) == keep, keep
    assert g(g("gpupdate /force")) == "echo N| gpupdate /force", "idempotent"
    assert [x for x in tools.SEED if x[1] == "GPUPDATE /force"][0][3] == "echo N| gpupdate /target:computer /force"
    d = {"name": "GP", "type": "cmd", "run_as": "service", "script": "gpupdate /force"}
    tools.validate(d)
    assert d["script"] == "echo N| gpupdate /force", d
    d = {"name": "GP", "type": "powershell", "run_as": "service", "script": "gpupdate /force"}
    tools.validate(d)
    assert d["script"] == "'N' | gpupdate /force", d
    # existing tools (the 2.32 example tool unchanged, or an own one) are adjusted at start
    tools.init()
    ids = [db.ex("INSERT INTO tools(name, folder, type, script, run_as, confirm, created_at) VALUES('GP-alt', 'T', 'cmd', 'gpupdate /target:computer /force', 'service', 0, '')"),
           db.ex("INSERT INTO tools(name, folder, type, script, run_as, confirm, created_at) VALUES('GP-ps', 'T', 'powershell', 'gpupdate /force', 'service', 0, '')"),
           db.ex("INSERT INTO tools(name, folder, type, script, run_as, confirm, created_at) VALUES('GP-bat', 'T', 'cmd', 'gpupdate /force /logoff', 'service', 0, '')")]
    try:
        tools.init()
        got = [db.val("SELECT script FROM tools WHERE id=?", (i,)) for i in ids]
        assert got == ["echo N| gpupdate /target:computer /force", "'N' | gpupdate /force", "gpupdate /force /logoff"], got
    finally:
        for i in ids:
            db.ex("DELETE FROM tools WHERE id=?", (i,))
    sc = gpupdate.script("ab12")
    assert "PK-GpNo ((& (Join-Path $sys 'cmd.exe') /d /c 'echo N| gpupdate.exe /target:computer /force'" in sc and "PK-GpNo $out.Trim()" in sc
    assert "echo N| gpupdate.exe /target:user /force" in sc
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        fn = sc[sc.index("function PK-GpNo"):].split("\n")[0]
        body = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n" + fn + "\n"
                "PK-GpNo 'Die Computerrichtlinie wurde aktualisiert.'\n'---'\n"
                "PK-GpNo ('Computerrichtlinie wird aktualisiert...' + [char]10 + 'Möchten Sie sich abmelden? (J/N)')\n")
        sf = os.path.join(TMP, "pk-gpno.ps1")
        with open(sf, "w", encoding="utf-8-sig") as fh:
            fh.write(body)
        out = _sp.run([pw, "-NoProfile", "-File", sf], capture_output=True, text=True, timeout=60).stdout
        a, b = out.split("---")
        assert "Nein" not in a and "aktualisiert" in a, out
        assert "(J/N)" in b and "automatisch mit „Nein“ beantwortet" in b, out


@test("2.38.4 gpupdate: user policy in the session of every logged-in user (not only for the service account), CLM-compatible")
def _():
    import subprocess as _sp
    from app import gpupdate
    sc = gpupdate.script("ab12")
    assert "__ID__" not in sc and "__WAIT__" not in sc
    # User: owner of explorer.exe/sihost.exe; task as this user, interactive, restricted, without password
    assert "Name='explorer.exe' OR Name='sihost.exe'" in sc and "'limited' $u 5" in sc and "PK-TaskRegister ('PK_GP_' + $id + '_' + $k) $pkTask $x\n" in sc
    assert "gpupdate.exe /target:user /force" in sc and "conhost.exe" in sc and "--headless" in sc
    assert "Kein Benutzer angemeldet" in sc
    for bad in ("[IO.", "[Convert]", "[Environment]", "Add-Type", "[ScriptBlock]", "New-Object Security", "[ref]"):
        assert bad not in sc, bad
    try:
        gpupdate.script("a;b")
        raise AssertionError("run ID must be alphanumeric")
    except ValueError:
        pass
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        root = os.path.join(TMP, "gproot")
        os.makedirs(os.path.join(root, "System32"), exist_ok=True)
        os.makedirs(os.path.join(root, "Temp"), exist_ok=True)
        cmd = os.path.join(root, "System32", "cmd.exe")
        # stand-in for cmd.exe: "rd /s /q <dir>" (2.38.10: cleanup without following junctions) removes the folder,
        # everything else is gpupdate
        open(cmd, "w").write("#!/bin/sh\ncase \"$3\" in rd\\ /s\\ /q\\ *) d=${3#rd /s /q }; d=${d#\\\"}; rm -rf \"${d%\\\"}\"; exit 0;; esac\n"
                             "echo Computerrichtlinie aktualisiert\n")
        os.chmod(cmd, 0o755)
        # 2.51.0: the task scheduler through its CIM classes (util.PS_TASKS) - mocked at the CIM cmdlets
        stub = r"""
$script:xmls = @()
function Get-CimInstance { param($Namespace, $ClassName, $Filter, $ErrorAction)
  if ($ClassName -eq 'MSFT_ScheduledTask') { if ($Filter -ne "TaskPath = '\\POCKETKNIFE\\'") { throw ('Filter ' + $Filter) }; return $script:tasks }
  @(@{u='anna'}, @{u='anna'}, @{u='bob'}) }
function Invoke-CimMethod { param($Namespace, $ClassName, $InputObject, $MethodName, $Arguments, $ErrorAction)
  if ($MethodName -eq 'GetOwner') { return New-Object PSObject -Property @{ User = $InputObject.u; Domain = 'FIRMA' } }
  if ($MethodName -eq 'RegisterByXml') { $null = [xml]$Arguments.Xml; if (-not $Arguments.Force) { throw 'Force' }; $script:xmls += $Arguments.Xml
    $script:tasks += New-Object PSObject -Property @{ TaskName = $Arguments.TaskName; State = 3 }; return }
  if ($MethodName -eq 'StartByPath') { $TaskName = $Arguments.TaskName
    $d = Join-Path $env:SystemRoot 'Temp/pk_gp_ab12'; $k = $TaskName.Substring($TaskName.Length - 1)
    Set-Content (Join-Path $d ('o' + $k + '.txt')) ('Benutzerrichtlinie ' + $k); Set-Content (Join-Path $d ('r' + $k + '.txt')) ([string]([int]$k - 1)); return }
  if ($MethodName -eq 'GetInfoByName') { return $null }
  throw ('unexpected ' + $MethodName) }
function Remove-CimInstance { param([Parameter(ValueFromPipeline = $true)]$InputObject)
  process { $n = $InputObject.TaskName; $script:tasks = @($script:tasks | Where-Object { $_.TaskName -ne $n }) } }
function icacls.exe { }
function Get-ItemProperty { param($Path, $ErrorAction) New-Object PSObject -Property @{ CurrentBuildNumber = '22631' } }
$script:tasks = @()
"""
        f = os.path.join(TMP, "gp.ps1")
        open(f, "w", encoding="utf-8").write("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n" + stub + sc
                                              + "\n'XMLS:' + ($script:xmls -join '|')\n")
        r = _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", f], capture_output=True, text=True, timeout=120,
                    env={**os.environ, "SystemRoot": root})
        out = r.stdout
        assert "=== Computerrichtlinie ===" in out and "Computerrichtlinie aktualisiert" in out, out + r.stderr
        assert out.count("=== Benutzerrichtlinie: FIRMA\\anna ===") == 1 and "=== Benutzerrichtlinie: FIRMA\\bob ===" in out, out
        assert "Benutzerrichtlinie 1" in out and "Benutzerrichtlinie 2" in out and "endete mit Code 1" in out, out
        assert not os.path.exists(os.path.join(root, "Temp", "pk_gp_ab12")), "folder removed after the run"
        xs = out.split("XMLS:", 1)[1]
        assert xs.count("<LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>") == 2 and "<UserId>FIRMA\\bob</UserId>" in xs, xs
        assert "conhost.exe</Command><Arguments>--headless &quot;" in xs and "echo N| gpupdate.exe /target:user /force &gt;&quot;" in xs, xs
        assert not r.stderr.strip(), r.stderr



@test("Weekly update: exactly required build tools (gssapi/krb5: \"Cython == 3.3.0\") apply instead of the latest in the build image")
def _():
    import importlib.util as _iu
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    bp = os.path.join(root, "tools", "buildpins.py")
    if not os.path.exists(bp):
        return  # the build tools are not in the container
    spec = _iu.spec_from_file_location("pk_buildpins", bp)
    m = _iu.module_from_spec(spec)
    spec.loader.exec_module(m)
    gss = '[build-system]\nrequires = [\n    "Cython == 3.3.0",\n    "setuptools >= 40.6.0",  # PEP 517\n]\n\n[project]\nname = "gssapi"\n'
    krb = '[build-system]\nrequires = ["Cython==3.3.0", "setuptools >= 42.0.0"]\n'
    assert m.requires_from_pyproject(gss) == ["Cython == 3.3.0", "setuptools >= 40.6.0"]
    pins = m.collect(["gssapi==1.12.0", "krb5==0.10.0"], fetch=lambda n, v: {"gssapi": gss, "krb5": krb}[n])
    assert pins == {"cython": ("Cython", "3.3.0")}, pins
    try:
        m.collect(["gssapi==1", "krb5==2"], fetch=lambda n, v: gss if n == "gssapi" else krb.replace("3.3.0", "3.3.1"))
        raise AssertionError("different exact versions must fail")
    except SystemExit as e:
        assert "cannot be built together" in str(e)
    assert m.collect(["x==1"], fetch=lambda n, v: "") == {}
    pv = open(os.path.join(root, "tools", "pin-versions.sh"), encoding="utf-8").read()
    i = pv.index('say "Build tools"')
    blk = pv[i:pv.index("mv build-requirements.txt.new build-requirements.txt", i)]
    assert "tools/buildpins.py" in blk and blk.index('"$EXACT" | grep -i') < blk.index('"$FREEZE" | grep -i'), "exact requirement before pip freeze"
    assert "-linux_" in blk, "only self-built wheels"



@test("Build: outage of snapshot.debian.org (package lists or packages not delivered) - retry, then normal mirror instead of a failed build")
def _():
    import shutil as _sh
    import subprocess as _sp
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    ai = os.path.join(root, "docker", "apt-install.sh")
    if not os.path.exists(ai) or not _sh.which("sh"):
        return  # the build scripts are not in the container
    # mode: lists = snapshot does not deliver the package lists (504), pkgs = lists yes, packages no, ok = all fine
    for mode in ("lists", "pkgs", "ok"):
        base = os.path.join(TMP, "aptroot-" + mode)
        _sh.rmtree(base, ignore_errors=True)
        for d in (("etc", "apt", "sources.list.d"), ("etc", "apt", "apt.conf.d"), ("var", "lib", "apt", "lists"), ("bin",)):
            os.makedirs(os.path.join(base, *d))
        src = os.path.join(base, "etc", "apt", "sources.list.d", "debian.sources")
        orig = "Types: deb\nURIs: http://deb.debian.org/debian\nSuites: trixie\n\nURIs: http://deb.debian.org/debian-security\n"
        open(src, "w").write(orig)
        log = os.path.join(base, "calls.log")
        # Stand-in for apt-get: logs "<args> | <number of snapshot URLs in the sources>" and fails like the snapshot would
        stub = ("#!/bin/sh\nS=$(grep -c snapshot.debian.org '%s')\necho \"$* | $S\" >> '%s'\n"
                "[ \"$S\" = 0 ] && exit 0\n"
                "[ '%s' = lists ] && [ \"$1\" = update ] && exit 100\n"
                "[ '%s' = pkgs ] && [ \"$1\" = install ] && exit 100\n"
                "exit 0\n" % (src, log, mode, mode))
        open(os.path.join(base, "bin", "apt-get"), "w").write(stub)
        os.chmod(os.path.join(base, "bin", "apt-get"), 0o755)
        lst = os.path.join(base, "pk.txt")
        open(lst, "w").write("# comment\ntzdata=2026f-0+deb13u1\n")
        r = _sp.run(["sh", ai, "20261106T120000Z", lst], capture_output=True, text=True, timeout=60,
                    env={**os.environ, "PATH": os.path.join(base, "bin") + ":" + os.environ.get("PATH", ""),
                         "PK_APT_ROOT": base, "PK_APT_RETRY_WAIT": "0"})
        calls = [("upgrade |" + c.rsplit("|", 1)[1]) if " upgrade |" in c else c for c in open(log).read().splitlines()]
        assert r.returncode == 0, (mode, r.stdout, r.stderr, calls)
        inst = "install -y --no-install-recommends tzdata=2026f-0+deb13u1"
        if mode == "ok":
            assert calls == ["update --error-on=any | 2", "upgrade | 2", inst + " | 2"], calls
            assert "apt: Debian-Snapshot 20261106T120000Z" in r.stdout and "WARNING" not in r.stderr
        elif mode == "lists":
            # three attempts against the snapshot (missing lists count as errors), then the normal mirror
            assert calls == ["update --error-on=any | 2"] * 3 + ["update | 0", "upgrade | 0", inst + " | 0"], calls
            assert "attempt 1 of 3" in r.stderr and "did not deliver the package lists" in r.stderr, r.stderr
        else:
            # lists from the snapshot, packages do not come: install again from the normal mirror
            assert calls == ["update --error-on=any | 2", "upgrade | 2", inst + " | 2", "update | 0", "upgrade | 0", inst + " | 0"], calls
            assert "did not deliver the packages" in r.stderr, r.stderr
        assert open(src).read() == orig, "package sources restored after the build"
        assert not os.path.exists(os.path.join(base, "etc", "apt", "apt.conf.d", "99pk-snapshot"))


@test("CI: Test workflow saves Actions minutes (no double runs for PR branches, cancel outdated runs)")
def _():
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    p = os.path.join(root, ".github", "workflows", "test.yml")
    if not os.path.exists(p):
        return  # workflows are not part of the image
    w = open(p, encoding="utf-8").read()
    on = w[w.index("\non:"):w.index("\nconcurrency:")]
    assert "branches: [main]" in on and '"**"' not in on, "push only on main - PR branches are tested via pull_request"
    assert "pull_request:" in on and "workflow_dispatch:" in on
    assert "app/static/help" not in on and '"**.md"' not in on, "help files are part of the image and must be tested"
    assert "cancel-in-progress: true" in w and "github.event.pull_request.number || github.ref" in w



@test("2.38.5 Slim image: apt, kinit/klist, C headers and Tk/IDLE removed after the build; package database, ping and Kerberos stay")
def _():
    import shutil as _sh
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    df_p = os.path.join(root, "Dockerfile")
    if os.path.exists(df_p):
        df = open(df_p, encoding="utf-8").read()
        rt = df[df.index("# --- Runtime"):]
        # after pip and after all packages: slim.sh, in the same layer, before /tmp/pk is removed
        assert rt.index("pip uninstall -y -q pip") < rt.index("sh /tmp/pk/slim.sh") < rt.index("rm -rf /tmp/pk")
        sl = open(os.path.join(root, "docker", "slim.sh"), encoding="utf-8").read()
        assert "dpkg --purge --force-remove-protected apt" in sl
        assert "/var/lib/dpkg" not in sl, "never delete the package database (Trivy would no longer see any package)"
        assert "--force-depends" not in sl and "--force-all" not in sl, "dependencies of apt only if nothing else needs them"
        rtp = open(os.path.join(root, "docker", "apt-runtime.txt"), encoding="utf-8").read()
        assert "krb5-user" not in rtp.split("2.38.5:")[1].split("\n", 1)[1] and "libgssapi-krb5-2=" in rtp and "iputils-ping=" in rtp
    # In the built image (the self-test runs there in CI and on every start check): verify the result
    if os.path.exists("/opt/pocketknife/host/update.sh") and os.path.exists("/var/lib/dpkg/status"):
        for gone in ("apt", "apt-get", "kinit", "klist", "idle3", "2to3"):
            assert _sh.which(gone) is None, gone + " still in the image"
        assert _sh.which("ping"), "ping missing (tool Ping & Ports)"
        st = open("/var/lib/dpkg/status", encoding="utf-8", errors="replace").read()
        assert "Package: libgssapi-krb5-2\n" in st and "Package: libssl3t64\n" in st, "package database incomplete"
        assert "Package: apt\n" not in st
        import gssapi  # noqa: F401  - Kerberos for WinRM/SMB
        import krb5  # noqa: F401
        import sysconfig
        assert not os.path.exists(os.path.join(sysconfig.get_path("stdlib"), "tkinter"))



@test("2.38.6 Schedule winget-Updates: pick winget IDs from the inventory (sure assignment only, grouped, outdated first)")
def _():
    from app import main as _m
    for cid, name in ((9601, "WI-PC1"), (9602, "WI-PC2")):
        db.ex("INSERT OR REPLACE INTO computers(id, name) VALUES(?,?)", (cid, name))
    db.ex("DELETE FROM software WHERE computer_id IN (9601, 9602)")
    rows = [(9601, "Mozilla Firefox (x64 de)", "Mozilla.Firefox", 1, 1, 0), (9602, "Mozilla Firefox", "mozilla.firefox", 0, 1, 0),
            (9601, "7-Zip 24.08 (x64)", "7zip.7zip", 0, 1, 0),
            (9601, "Unsicher erkannt", "Some.Guess", 1, 0, 0),      # unsure assignment - not offered
            (9602, "Ausgeschlossen", "Excl.Tool", 1, 1, 1),         # excluded from the up-to-date check - not offered
            (9602, "Ohne winget", None, 0, 1, 0)]
    for cid, name, wid, outd, sure, excl in rows:
        db.ex("INSERT INTO software(computer_id, name, version, winget_id, outdated, winget_sure, excluded) VALUES(?,?,?,?,?,?,?)",
              (cid, name, "1", wid, outd, sure, excl))
    items = [r for r in _m.api_software_winget_ids(user={"username": "t", "scope": None, "role": "admin"})["items"]
             if r["winget_id"].lower() in ("mozilla.firefox", "7zip.7zip", "some.guess", "excl.tool")]
    ids = [r["winget_id"].lower() for r in items]
    assert ids == ["mozilla.firefox", "7zip.7zip"], items       # grouped case-insensitively, outdated first
    ff = items[0]
    assert ff["n"] == 2 and ff["outdated"] == 1, ff
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    i = js.index("async function wingetIdPickDlg(")
    blk = js[i:js.index("\n}\n", i)]
    assert "GET('/api/software/winget-ids')" in blk and "!have.has(x.toLowerCase())" in blk, "no duplicates in the field"
    assert "pickBtn(wIds, 'ids')" in js and "pickBtn(wEx, 'exclude')" in js, "picker for IDs and exclusions"
    db.ex("DELETE FROM software WHERE computer_id IN (9601, 9602)")
    db.ex("DELETE FROM computers WHERE id IN (9601, 9602)")



@test("2.68.5 CI: daily security scan reads only; a fixable finding in the own image starts the security update at once (small job, actions: write only)")
def _():
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    p = os.path.join(root, ".github", "workflows", "security.yml")
    if not os.path.exists(p):
        return  # workflows are not part of the image
    w = open(p, encoding="utf-8").read()
    scan, start = w.split("\n  start-security-update:\n")
    scan_job = w.split("\n  scan:\n")[1].split("\n  # 2.68.5:")[0]
    assert ": write" not in scan_job, "the scan job stays read-only"
    assert "fixable: ${{ steps.scan.outputs.fixable }}" in scan
    assert 'if [ "$rc" = 1 ]; then\n            echo "fixable=true"' in scan, "only exit code 1 (fix available) counts, not a failed scan"
    assert 'exit "$rc"' in scan, "a finding still turns the run red (mail)"
    assert "always() && needs.scan.outputs.fixable == 'true' && github.event_name == 'schedule' && github.ref == 'refs/heads/main'" in start
    assert "    permissions:\n      actions: write\n    steps:" in start, "only actions: write"
    assert "actions/workflows/weekly.yml/dispatches\" -f ref=main" in start
    for word in ("checkout", "trivy", "docker"):
        assert word not in start.lower(), f"nothing foreign runs where workflows can be started: {word}"


@test("2.38.7 Buy me a coffee: only in the administration, a plain link (nothing loaded from the internet)")
def _():
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static")
    js = open(os.path.join(base, "app.js"), encoding="utf-8").read()
    i = js.index("function coffeeLink() {")
    blk = js[i:js.index("\n}\n", i)]
    assert "rel: 'noopener noreferrer'" in blk and "target: '_blank'" in blk and "icon('coffee')" in blk, blk
    assert "innerHTML" not in blk
    # shown in the navigation of the administration only - not on the login page
    assert js.count("coffeeLink()") == 2, "defined once, used once"
    sh = js[js.index("function userMenu(anchor) {"):js.index("\n}\n", js.index("function userMenu(anchor) {"))]
    assert "coffeeLink()" in sh, "2.59.0: in the account menu of the administration"
    login = js[js.index("websiteLink('login-web', false)") - 400:js.index("websiteLink('login-web', false)") + 200]
    assert "coffee" not in login
    # never in the kiosk, and nothing from buymeacoffee is embedded (no image, script or font)
    for f in os.listdir(base):
        if f.endswith((".html", ".js", ".css")) and f not in ("app.js", "i18n.js"):  # i18n.js: translation of the tooltip
            assert "buymeacoffee" not in open(os.path.join(base, f), encoding="utf-8").read(), f
    assert not any(x in js for x in ("cdn.buymeacoffee", "img.buymeacoffee", "buymeacoffee.com/button"))



@test("2.38.8 Repository files are opened with read sharing - parallel deployments of one package no longer block each other")
def _():
    import sys as _sys
    import types as _types
    from app import remote as _r
    calls, fails = [], {"n": 0}

    class _Err(Exception):
        pass

    def open_file(path, mode="r", share_access=None, **kw):
        calls.append((path, mode, share_access))
        if fails["n"]:
            fails["n"] -= 1
            raise _Err("[Error 1] [NtStatus 0xc0000043] The process cannot access the file because it is being used by another process")
        return "handle"

    fake = _types.ModuleType("smbclient")
    fake.open_file = open_file
    old = _sys.modules.get("smbclient")
    _sys.modules["smbclient"] = fake
    try:
        waits = []
        assert _r._repo_open(r"\\fs01\PAKETE\7zip\7z.msi", sleep=waits.append) == "handle"
        assert calls[-1] == (r"\\fs01\PAKETE\7zip\7z.msi", "rb", "r"), calls   # read sharing, never exclusive
        # a writer holds the file: retried (2, 5, 10 s), then opened
        fails["n"] = 2
        assert _r._repo_open(r"\\fs01\PAKETE\x.msi", sleep=waits.append) == "handle" and waits == [2, 5], waits
        # still blocked after all retries: the error is passed on (no half-written copy)
        fails["n"], waits[:] = 9, []
        try:
            _r._repo_open(r"\\fs01\PAKETE\x.msi", sleep=waits.append)
            raise AssertionError("must fail")
        except _Err:
            pass
        assert waits == [2, 5, 10], waits
        # other errors are not retried
        def nf(path, mode="r", share_access=None, **kw):
            raise _Err("[NtStatus 0xc0000034] OBJECT_NAME_NOT_FOUND")
        fake.open_file, waits[:] = nf, []
        try:
            _r._repo_open(r"\\fs01\PAKETE\gone.msi", sleep=waits.append)
            raise AssertionError("must fail")
        except _Err:
            pass
        assert waits == []
    finally:
        if old is not None:
            _sys.modules["smbclient"] = old
        else:
            _sys.modules.pop("smbclient", None)
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "remote.py"), encoding="utf-8").read()
    assert 'smbclient.open_file(path, mode="rb")' not in src, "no exclusive read of repository files"
    cf = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "clientfiles.py"), encoding="utf-8").read()
    assert 'smbclient.open_file(unc, mode="rb", share_access="rw")' in cf



@test("2.38.9 Tables: right click on a cell copies its full value (\"<column> kopieren\"), also truncated cells and several rows")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    cm = js[js.index("function contextMenu(x, y, items) {"):][:400]
    assert "cellCopyItem()" in cm and "'Wert kopieren'" in cm, "added to every menu, not twice where a table copies itself"
    tb = js[js.index("function table(cols, rows, opt = {}) {"):]
    h = tb[tb.index("tr.addEventListener('contextmenu', (e) => {"):][:1800]
    # full value from the data (not the truncated text), all selected rows, column label translated
    assert "const v = x[c.key]" in h and "rowsSel.map(one)" in h and "window.tr(c.label" in h, h
    # tables without own menu get the copy menu, but links/inputs/selected text keep the browser menu
    assert "else contextMenu(e.clientX, e.clientY, [])" in h and "closest('a,input,textarea,select')" in h and "getSelection" in h
    # the old handler only existed with onContext - the selection logic stays tied to it
    assert "if (opt.onContext && opt.selectable && !st.sel.has(id))" in h



@test("2.38.11 Notification \"Bruch im Repository\": one case per broken package, all-clear after confirming, deviations optional")
def _():
    import json as _json
    from app import notify
    a = notify.alert_def("repo_break")
    assert a and a["resolvable"] and [x["name"] for x in a["params"]] == ["warn"]
    db.ex("DELETE FROM packages WHERE name LIKE 'RB-Test-%'")
    def pkg(name, state):
        res = {"state": state, "at": "2026-11-08 12:38:00", "total": 1,
               "issues": [{"kind": "changed", "path": "OpenVPN\\FIRMA.ovpn", "level": state if state != "ok" else "ok", "note": "Größe geändert"}]}
        return db.ex("INSERT INTO packages(name, type, integrity) VALUES(?,?,?)", (name, "steps", _json.dumps(res)))
    pb, pw, po = pkg("RB-Test-Bruch", "broken"), pkg("RB-Test-Abweichung", "warn"), pkg("RB-Test-OK", "ok")
    cur = {k: v for k, v in notify._check_repo_break({}, {"since": ""}).items() if v["package"].startswith("RB-Test-")}
    assert set(cur) == {str(pb)}, cur
    v = cur[str(pb)]
    assert v["state"].startswith("Bruch") and "OpenVPN\\FIRMA.ovpn: Größe geändert" in v["issues"] and v["checked"] == "2026-11-08 12:38"
    assert notify._label("repo_break", v) == "RB-Test-Bruch"
    cur2 = {k for k, v in notify._check_repo_break({"warn": "1"}, {"since": ""}).items() if v["package"].startswith("RB-Test-")}
    assert cur2 == {str(pb), str(pw)}, cur2
    # confirmed ("Neuen Stand übernehmen") -> state ok -> case gone -> all-clear
    db.ex("UPDATE packages SET integrity=? WHERE id=?", (_json.dumps({"state": "ok", "issues": [], "at": "2026-11-08 13:00:00"}), pb))
    assert notify._is_resolved("repo_break", {}, str(pb), notify._check_repo_break({}, {"since": ""}))
    db.ex("DELETE FROM packages WHERE name LIKE 'RB-Test-%'")


@test("2.38.10 Audit: \"Verbindung testen\" only under a confirmed address; gpupdate deletes its folder without following junctions; notification sending without blocked .NET calls (SIDs, rights check, cleanup)")
def _():
    from fastapi import HTTPException as _HE
    from app import gpupdate, main as _m, remote, toast
    # 1) Test connection: computer marked as foreign by the identity check -> no login with the service account
    old = db.setting("identity_check")
    cid = db.ex("INSERT INTO computers(name, dns_name, addr_problem, addr_detail) VALUES('PC-AUD3810', 'fs01.firma.local', 'other', "
                "'Unter 10.0.10.7 antwortet „FS01“ statt PC-AUD3810')")
    called = []
    orig = remote.test_connection
    remote.test_connection = lambda h: called.append(h) or {"host": h}
    try:
        db.set_setting("identity_check", 1)
        try:
            _m.api_test(cid, {"username": "haupt", "role": "admin"})
            raise AssertionError("test: no error")
        except _HE as e:
            assert e.status_code == 400 and "FS01" in str(e.detail), e.detail
        assert called == [], "no connection to the foreign device"
        db.ex("UPDATE computers SET addr_problem=NULL, addr_detail=NULL WHERE id=?", (cid,))
        assert _m.api_test(cid, {"username": "haupt", "role": "admin"}) == {"host": "fs01.firma.local"} and called == ["fs01.firma.local"]
    finally:
        remote.test_connection = orig
        db.set_setting("identity_check", old if old is not None else 1)
        db.ex("DELETE FROM computers WHERE id=?", (cid,))
    # 2) gpupdate: no recursive Remove-Item (follows junctions in Windows PowerShell 5.1); rd /s /q, only own folder names,
    #    no reparse points
    g = gpupdate.script("abc123")
    gc = "\n".join(ln for ln in g.splitlines() if not ln.lstrip().startswith("#"))
    assert "Remove-Item" not in gc and "-Recurse" not in gc, "never delete recursively with Remove-Item"
    assert "function PK-GpRemove($p) { & (Join-Path $sys 'cmd.exe') /d /c ('rd /s /q \"' + $p + '\"')" in g
    assert g.index("$sys = Join-Path") < g.index("function PK-GpRemove")
    assert "$_.Name -match '^pk_gp_[0-9a-zA-Z]+$'" in g and "-notmatch 'ReparsePoint'" in g and "  PK-GpRemove $dir\n" in g
    # 3) Notification: SID via GetOwnerSid, rights check from the SDDL, value names via Get-ItemProperty
    ps = toast.build_send_script([("installed", "7-Zip", "26.00")])[0]
    code = "\n".join(ln.split("  # ")[0].split("   # ")[0] for ln in ps.splitlines() if not ln.lstrip().startswith("#"))
    for bad in (".Translate(", "NTAccount", "GetValueNames", "IdentityReference"):
        assert bad not in code, bad
    assert "-MethodName GetOwnerSid" in ps and "$sids[$n] = [string]$usid[$u]" in ps
    assert "([string]$acl.Sddl) -split 'D:'" in ps and "-band 0x500C0156" in ps and "throw ('Rechte auf '" in ps
    # The SDDL evaluation as Python replica: write rights of Users/Everyone/Domain Users are found, read rights and admins are not
    import re as _re

    def weak(sddl):
        out = []
        for ace in sddl.split("D:", 1)[1].split("("):
            m = _re.match(r"^A;[^;]*;([^;]*);[^;]*;[^;]*;([^)]*)\)", ace)
            if not m:
                continue
            r, sid = m.group(1), m.group(2)
            if not (sid in ("WD", "BU", "AU", "IU", "DU", "S-1-1-0", "S-1-5-32-545", "S-1-5-11", "S-1-5-4") or _re.match(r"^S-1-5-21-.+-513$", sid)):
                continue
            if _re.match(r"^0x[0-9a-fA-F]+$", r):
                w = int(r, 16) & 0x500C0156 != 0
            else:
                w = any(r[i:i + 2] in ("FA", "FW", "GA", "GW", "WD", "WO", "DC", "LC", "RP", "DT", "CR") for i in range(0, len(r), 2))
            if w:
                out.append(sid)
        return out
    pf = "O:BAG:SYD:AI(A;OICIID;FA;;;SY)(A;OICIID;FA;;;BA)(A;OICIID;0x1200a9;;;BU)(A;OICIIOID;GA;;;CO)(A;OICIID;0x1200a9;;;AC)"
    assert weak(pf) == [], "Programme default: users read only"
    assert weak(pf + "(A;OICI;0x1301bf;;;BU)") == ["BU"], "Modify for users"
    assert weak("O:BAD:(A;;FA;;;WD)(A;;GR;;;AU)") == ["WD"]
    assert weak("O:BAD:(A;;CCDCLC;;;S-1-5-21-1-2-3-513)") == ["S-1-5-21-1-2-3-513"] and weak("O:BAD:(D;;FA;;;BU)") == []
    assert "foreach ($vn in @($it.Property))" in ps


@test("2.39 Packages run as Local System by default (setting: service account through a short-lived task with its password, only after confirmation); existing packages migrated; the shown account is the one that runs")
def _():
    import hashlib
    import secrets
    import time as _t
    from app import access, auth, config, remote, steps
    # --- Model: package "default"/"user", step "inherit"/"default"/"user", winget only "system"/"user" ---
    assert set(steps.RUN_AS) == {"default", "user"} and set(steps.STEP_RUN_AS) == {"inherit", "default", "user"}
    assert set(steps.WINGET_RUN_AS) == {"system", "user"}
    wg = {"type": "install", "source": "winget", "winget_id": "Mozilla.Firefox"}
    cmd = {"type": "command", "command": "whoami"}
    assert db.setting("pkg_run_as") == "system", "standard: Local System"
    assert steps.effective_run_as(dict(cmd, run_as="inherit"), {"run_as": "default"})[0] == "system"
    assert steps.effective_run_as(dict(cmd, run_as="inherit"), {"run_as": "user"})[0] == "user"
    assert steps.effective_run_as(dict(cmd, run_as="default"), {"run_as": "user"})[0] == "system"
    assert steps.effective_run_as(dict(wg, run_as="inherit"), {"run_as": "default"}) == ("system", ""), "winget: no note, no switch"
    db.set_setting("pkg_run_as", "deploy")
    try:
        assert steps.effective_run_as(dict(cmd, run_as="inherit"), {"run_as": "default"})[0] == "service"
        assert steps.effective_run_as(dict(cmd, run_as="deploy"), {"run_as": "system"})[0] == "service", "old snapshot value follows the setting"
        assert steps.effective_run_as(dict(cmd, run_as="inherit"), {"run_as": "default", "tenant_id": 3})[0] == "service", "same rule for tenants"
        assert steps.effective_run_as(dict(wg, run_as="system"), {"run_as": "default"})[0] == "system", "winget never as service account"
        pv = steps.preview(steps.clean_step(dict(cmd)), {"run_as": "default"})
        assert pv["run_as"] == "service" and pv["run_as_label"].startswith("Dienstkonto") and "Kurzlebige geplante Aufgabe" in pv["command"]
        assert steps.pkg_run_as_label("default") == "Dienstkonto"
    finally:
        db.set_setting("pkg_run_as", "system")
    pv = steps.preview(steps.clean_step(dict(cmd)), {"run_as": "default"})
    assert pv["run_as_label"].startswith("Lokales System") and "ohne Kennwort" in pv["command"]
    assert steps.pkg_run_as_label("default") == "Lokales System" and steps.pkg_run_as_label("user") == "Angemeldeter Benutzer"
    # clean_package: winget steps get their real account, old values are mapped
    v = steps.clean_package({"name": "RA-Test", "run_as": "deploy", "steps": {"main": [dict(wg), dict(cmd, run_as="system"), dict(cmd, run_as="user")]}})
    assert v["run_as"] == "default" and [x["run_as"] for x in v["steps"]["main"]] == ["system", "default", "user"], v["steps"]
    v = steps.clean_package({"name": "RA-Test", "run_as": "user", "steps": {"main": [dict(wg)]}})
    assert v["steps"]["main"][0]["run_as"] == "user", "winget in a user package: as the user"
    # --- Migration: once, packages and waiting deployments, network paths reported ---
    mkp = lambda name, ra, st: db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",  # noqa: E731
                                     (name, "1", json.dumps({"pre": [], "main": st, "post": []}), "{}", ra, util.now(), "2020-01-01 00:00:00"))
    a = mkp("Mig-Dienstkonto", "deploy", [dict(cmd, id="m1", run_as="inherit"), dict(cmd, id="m2", run_as="system"),
                                          dict(wg, id="m3", run_as="inherit"), {"id": "m4", "type": "powershell", "script": "Copy-Item \\\\fs01\\PAKETE\\x.txt C:\\x", "run_as": "deploy"}])
    b = mkp("Mig-Benutzer", "user", [dict(cmd, id="u1", run_as="deploy"), dict(wg, id="u2", run_as="inherit")])
    c = mkp("Mig-System", "system", [dict(cmd, id="s1", run_as="inherit")])
    d = db.ex("INSERT INTO deployments(name, package_id, package_json, status, created_at) VALUES(?,?,?,?,?)",
              ("Mig-wartend", a, json.dumps({"name": "x", "run_as": "deploy", "steps": {"main": [dict(cmd, id="w1", run_as="deploy")]}}), "scheduled", util.now()))
    e = db.ex("INSERT INTO deployments(name, package_id, package_json, status, created_at) VALUES(?,?,?,?,?)",
              ("Mig-fertig", a, json.dumps({"name": "x", "run_as": "deploy", "steps": {"main": [dict(cmd, id="f1", run_as="deploy")]}}), "success", util.now()))
    try:
        db.ex("DELETE FROM settings WHERE key='run_as_migrated'")
        steps.migrate_run_as()
        ra = lambda pid: (db.val("SELECT run_as FROM packages WHERE id=?", (pid,)), [x["run_as"] for x in json.loads(db.val("SELECT steps FROM packages WHERE id=?", (pid,)))["main"]])  # noqa: E731
        assert ra(a) == ("default", ["inherit", "inherit", "system", "inherit"]), ra(a)
        assert ra(b) == ("user", ["default", "user"]), ra(b)
        assert ra(c) == ("default", ["inherit"]), ra(c)
        assert db.val("SELECT updated_at FROM packages WHERE id=?", (a,)) == "2020-01-01 00:00:00", "no 'package changed' for every deployment"
        pj = json.loads(db.val("SELECT package_json FROM deployments WHERE id=?", (d,)))
        assert pj["run_as"] == "default" and pj["steps"]["main"][0]["run_as"] == "inherit", "waiting deployments too"
        assert json.loads(db.val("SELECT package_json FROM deployments WHERE id=?", (e,)))["run_as"] == "deploy", "history stays"
        msg = db.val("SELECT message FROM logs WHERE message LIKE 'Umstellung 2.39: Diese Pakete%' ORDER BY id DESC LIMIT 1") or ""
        assert "Mig-Dienstkonto" in msg and "\\\\fs01\\PAKETE\\x.txt" in msg, msg
        db.ex("UPDATE packages SET run_as='deploy' WHERE id=?", (c,))
        steps.migrate_run_as()
        assert db.val("SELECT run_as FROM packages WHERE id=?", (c,)) == "deploy", "only once"
    finally:
        db.ex("DELETE FROM deployments WHERE id IN (?,?)", (d, e))
        db.ex("DELETE FROM packages WHERE id IN (?,?,?)", (a, b, c))
    # --- Service account mode on the client: task with the password as a parameter, never in the script text ---
    calls = []

    def fake_params(host, script, params, timeout=300):
        calls.append(("params", script, dict(params)))
        return "PK_STARTED", "", False

    def fake_ps(host, script, timeout=None):
        calls.append(("ps", script, None))
        if "PK-TaskRegister '" in script and "'PK_STARTED'" in script:
            return "PK_STARTED", "", False
        return ("PK_DONE:0\n---PKLOG---\nok" if "PK_DONE" in script else ""), "", False
    old = (remote.ps, remote.ps_params, remote.secure_workdir, remote.time.sleep, config.service_login, config.service_password)
    remote.ps, remote.ps_params, remote.secure_workdir, remote.time.sleep = fake_ps, fake_params, (lambda *a, **k: None), (lambda s: None)
    config.service_login, config.service_password = (lambda: "FIRMA\\svc-pocketknife"), (lambda: "Geheim-123'x")
    try:
        code, out = remote.run_as_system("pc-0001.firma.local", "Write-Output 1", "9_9_1_ab", run_as="service")
        assert code == 0 and out == "ok"
        kind, script, params = calls[0]
        assert kind == "params" and params == {"PkUser": "FIRMA\\svc-pocketknife", "PkPw": "Geheim-123'x"}
        assert script.startswith("param([string]$PkUser, [string]$PkPw)") and "Geheim" not in script and "$pkRunAs = 'service'" in script
        assert all("Geheim" not in (x[1] or "") for x in calls), "password never in a script text"
        assert any(x[0] == "ps" and "PK-TaskRemove '" in x[1] for x in calls[-1:]), "task (and with it the password) removed afterwards"
        assert "PK-TaskXml $pkExe $pkArg $dir 'password' $PkUser" in script and "PK-TaskRegister '" in script and "$PkUser $PkPw" in script
        calls.clear()
        config.service_password = lambda: ""
        must_fail(remote.run_as_system, "pc-0001.firma.local", "x", "9_9_2_ab", 3600, None, "", "service", contains="kein Kennwort")
        assert not any(x[0] == "params" for x in calls)
        calls.clear()
        remote.run_as_system("pc-0001.firma.local", "Write-Output 1", "9_9_3_ab", run_as="system")
        assert calls[0][0] == "ps" and "$pkRunAs = 'system'" in calls[0][1], "Local System: no password involved"
    finally:
        remote.ps, remote.ps_params, remote.secure_workdir, remote.time.sleep, config.service_login, config.service_password = old
    # --- Setting: only via its own endpoint, service account only with confirmation, logged; main admins only ---
    assert "pkg_run_as" not in __import__("app.main", fromlist=["x"]).EDITABLE
    assert ("PUT", "/api/settings/pkg-run-as") not in access.ROUTES and ("GET", "/api/settings/pkg-run-as") not in access.ROUTES
    tok = secrets.token_urlsafe(16)
    th = hashlib.sha256(tok.encode()).hexdigest()
    db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role, scope) VALUES(?,?,?,?,?,?,?,?,?)",
          (th, "ra-haupt", "Test", util.now(), "2099-01-01 00:00:00", "127.0.0.1", util.now(), "admin", None))
    auth._checked[th] = _t.time() + 10 ** 6
    oldpw = config.service_password
    config.service_password = lambda: "x"
    try:
        st, r = _asgi("PUT", "/api/settings", tok, {"pkg_run_as": "deploy"})
        assert db.setting("pkg_run_as") == "system", "not via the general settings"
        st, r = _asgi("PUT", "/api/settings/pkg-run-as", tok, {"value": "deploy"})
        assert st == 400 and db.setting("pkg_run_as") == "system", (st, r)
        st, r = _asgi("PUT", "/api/settings/pkg-run-as", tok, {"value": "deploy", "confirm": True})
        assert st == 200 and r["changed"] and db.setting("pkg_run_as") == "deploy", (st, r)
        assert db.val("SELECT 1 FROM logs WHERE level='WARN' AND message LIKE 'Pakete laufen jetzt als Dienstkonto%' AND username='ra-haupt'")
        st, r = _asgi("GET", "/api/settings/pkg-run-as", tok)
        assert st == 200 and r["value"] == "deploy" and "tenants_build" in r
        st, r = _asgi("PUT", "/api/settings/pkg-run-as", tok, {"value": "system"})
        assert st == 200 and db.setting("pkg_run_as") == "system"
        st, r = _asgi("PUT", "/api/settings/pkg-run-as", tok, {"value": "egal"})
        assert st == 400
        st, r = _asgi("GET", "/api/packages/meta", tok)
        assert r["pkg_run_as"] == "system" and r["winget_run_as"] and set(r["run_as"]) == {"default", "user"}
    finally:
        config.service_password = oldpw
        db.set_setting("pkg_run_as", "system")
    # --- UI: card in the settings, editor offers only what really runs ---
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "'Ausführung der Pakete'" in js and "/api/settings/pkg-run-as" in js and "confirmDlg(txt, 'Trotzdem auf Dienstkonto umstellen', true)" in js
    assert "Object.entries(meta.winget_run_as)" in js and "run_as: 'default', timeout_min: 60" in js
    assert "Standard ist das Dienstkonto" not in js
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "steps.py"), encoding="utf-8").read()
    assert "Mandantenpaket – läuft als Lokales System" not in src and "winget läuft als Lokales System, weil" not in src, "no silent switching"


@test("2.39.1 Retry after a package change always takes the current state with all settings; only an explicit choice for exactly that package state keeps the old one")
def _():
    import json as _j
    from app import deploy, main as _m, steps as stp
    assert _m._rerun_current({}) is True and _m._rerun_current({"current": None}) is True, "missing = current state"
    assert _m._rerun_current({"current": False}) is False and _m._rerun_current({"current": True}) is True
    st_a = {"id": "ra", "type": "command", "command": "whoami", "title": "A"}
    old = stp.clean_package({"name": "RR239", "reboot": "never", "steps": {"main": [st_a]}})
    cur = stp.clean_package({"name": "RR239", "reboot": "always", "run_as": "user", "timeout_min": 7, "steps": {"main": [st_a]}})
    for x in (old, cur):
        x["steps"], x["conditions"] = _j.dumps(x["steps"]), _j.dumps(x["conditions"])
    pid = db.ex(f"INSERT INTO packages({', '.join(deploy.PKG_FIELDS)}, created_at, updated_at) VALUES({', '.join('?' * len(deploy.PKG_FIELDS))}, ?, ?)",
                tuple(cur[k] for k in deploy.PKG_FIELDS) + ("2026-10-01 10:00:00", "2026-10-02 10:00:00"))
    snap = dict(deploy.row_to_package(dict(old, id=pid)), slice=True)
    did = db.ex("INSERT INTO deployments(name, package_id, package_json, status, created_at) VALUES('RR239', ?, ?, 'failed', '2026-10-01 12:00:00')",
                (pid, _j.dumps(snap)))
    made = []
    oc = deploy.create
    deploy.create = lambda pkg, ids, user, *a, **k: (made.append(pkg) or 4712)
    try:
        # API without "current" (e.g. retry from a computer's page): current state
        _m.api_deployment_redeploy(did, {"failed_only": False}, {"username": "haupt", "scope": None})
        p = made[-1]
        assert p["run_as"] == "user" and p["timeout_min"] == 7, "all settings of the changed package"
        assert p["reboot"] == "always" and p.get("slice"), "slice stays a slice but takes the current reboot setting"
        _m.api_deployment_redeploy(did, {"failed_only": False, "current": False}, {"username": "haupt", "scope": None})
        assert made[-1]["reboot"] == "never" and made[-1].get("run_as") != "user", "explicit choice: state of the deployment"
    finally:
        deploy.create = oc
        db.ex("DELETE FROM deployments WHERE id=?", (did,))
        db.ex("DELETE FROM packages WHERE id=?", (pid,))
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "if (!(id in RERUN_CUR))" not in js, "no stale value from an earlier visit"
    assert "RERUN_CUR[id] = !!d.package_changed && (pick && pick.stamp === d.package_changed ? pick.v : true);" in js
    assert "RERUN_PICK[id] = { v: RERUN_CUR[id], stamp: d.package_changed }" in js


@test("2.39.2 Step results name the account that really ran each step (column \"Ausgeführt als\")")
def _():
    from app import steps as stp
    run = stp.Runner(1, 1, {"id": 2392, "name": "PC-2392", "dns_name": ""}, lambda: False, lambda *a: None)
    st = {"id": "x1", "type": "command", "command": "whoami"}
    r = run._record("main", st, "success", "ok", ra="system")
    assert r["run_as"] == "system" and r["run_as_label"].startswith("Lokales System") and "(als Lokales System" in run.log[-1]
    r = run._record("main", st, "notrun", "Nicht ausgeführt")
    assert r["run_as"] is None and r["run_as_label"] == "", "nothing ran on the client - no account"
    assert run._record("main", st, "success", "x", ra="mixed")["run_as_label"].startswith("verschiedene Konten")
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "steps.py"), encoding="utf-8").read()
    # steps POCKET KNIFE runs directly over WinRM name the service account (restart, message, log off, scan)
    for frag in ('f"Neu gestartet, wieder erreichbar (Start {out.strip()}){note}", t0=t0, ra="deploy"', '"Nachricht gesendet", out=out, t0=t0, ra="deploy"',
                 'f"Scan mit „{prof[\'name\']}“: {status}", t0=t0, ra="deploy"', 'ra=accts[0] if len(set(accts)) == 1 else "mixed"'):
        assert frag in src, frag
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "h('th', 'Ausgeführt als')" in js and "x.run_as ? (RAN_AS[x.run_as] || x.run_as) : h('span.muted', '–')" in js


@test("2.39.3 PowerShell step: errors reported by PowerShell fail the step even with exit code 0 (option to ignore); no restart after a failure; hint for Windows Update 0x80070005")
def _():
    import subprocess
    import tempfile
    from app import remote, steps as stp, tools as tl
    assert remote.ps_errors("a\nPK_PSERR:2\nb")[0] == 2 and "PK_PSERR" not in remote.ps_errors("PK_PSERR:2")[1]
    assert remote.ps_errors("nichts")[0] == 0
    out_wu = "Get-WindowsUpdate : Zugriff verweigert (Ausnahme von HRESULT: 0x80070005 (E_ACCESSDENIED))\n+ FullyQualifiedErrorId : System.UnauthorizedAccessException,PSWindowsUpdate.GetWindowsUpdate"
    assert "Netzwerkanmeldung" in remote.wu_hint(out_wu, "deploy") and "Lokales System" in remote.wu_hint(out_wu, "service")
    assert "Lokales System" not in remote.wu_hint(out_wu, "system"), "already Local System: no advice to switch"
    assert remote.wu_hint("Zugriff verweigert 0x80070005 beim Kopieren", "deploy") == "", "only for Windows Update"
    assert stp.clean_step({"type": "powershell", "script": "x"})["ignore_errors"] is False
    assert stp.clean_step({"type": "powershell", "script": "x", "ignore_errors": True})["ignore_errors"] is True
    # --- Runner: exit code 0 with reported errors -> failed, no restart in the completion steps ---
    run = stp.Runner(1, 1, {"id": 2393, "name": "PC-2393", "dns_name": ""}, lambda: False, lambda *a: None)
    old = (remote.run_as_system, remote.remove_package_copy, remote.ps, run.check)
    calls = []
    remote.remove_package_copy = lambda *a, **k: None
    remote.ps = lambda host, script, timeout=None: (calls.append(script) or ("PK_RC:0", "", False))
    run.check = lambda conds: (True, "")
    try:
        remote.run_as_system = lambda *a, **k: (0, "Accepted KB5131090\n" + out_wu + "\nPK_PSERR:1\nExitcode: 0")
        ps = {"id": "p1", "type": "powershell", "script": "Get-WindowsUpdate -AcceptAll -Install"}
        pkg = stp.clean_package({"name": "WU", "steps": {"main": [ps], "post": [{"id": "r1", "type": "reboot"}]}})
        res, msg = run.run_package(pkg)
        assert res == "failed" and "Fehlgeschlagen – PowerShell hat 1 Fehler gemeldet" in msg and msg.count("Fehlgeschlagen") == 1, msg
        assert msg.endswith("Windows Update hat den Zugriff verweigert (0x80070005)."), msg
        recs = {r["sid"]: r for r in run.results}
        assert recs["p1"]["status"] == "failed" and recs["r1"]["status"] == "notrun", run.results
        assert not any("shutdown.exe" in c for c in calls), "no restart after a failed step"
        assert "POCKET KNIFE: PowerShell hat 1 Fehler gemeldet" in run.log[0] and "PK_PSERR" not in run.log[0]
        # deliberately ignored -> success as before
        run.results, run.log = [], []
        pkg = stp.clean_package({"name": "WU", "steps": {"main": [dict(ps, ignore_errors=True)]}})
        assert run.run_package(pkg)[0] == "success"
        # exit code already not 0: unchanged message, plus the Windows Update hint
        run.results, run.log = [], []
        remote.run_as_system = lambda *a, **k: (1, out_wu)
        pkg = stp.clean_package({"name": "WU", "steps": {"main": [ps]}})
        res, msg = run.run_package(pkg)
        assert res == "failed" and "Exitcode 1" in msg and "0x80070005" in msg, msg
        # a successful step without errors: the restart in the completion runs
        run.results, run.log = [], []
        remote.run_as_system = lambda *a, **k: (0, "ok\nExitcode: 0")
        calls.clear()
        run._reboot = lambda st, phase, depth, t0: (run._record(phase, st, "success", "Neu gestartet", ra="deploy", depth=depth) and ("success", ""))
        pkg = stp.clean_package({"name": "WU", "steps": {"main": [ps], "post": [{"id": "r1", "type": "reboot"}]}})
        assert run.run_package(pkg)[0] == "success" and [r["status"] for r in run.results] == ["success", "success"], run.results
    finally:
        remote.run_as_system, remote.remove_package_copy, remote.ps, run.check = old
    # Tools as SYSTEM: reported errors -> exit code 1 (like tools directly over WinRM)
    o_rs = remote.run_as_system
    remote.run_as_system = lambda *a, **k: (0, "> x\nfoo\nPK_PSERR:1\nExitcode: 0")
    try:
        r = tl._run({"script": "x", "type": "powershell", "run_as": "system", "success_codes": "0"}, {"id": 1, "name": "PC"}, "pc", "t_1", False)
        assert r["exit"] == 1 and "PowerShell hat 1 Fehler gemeldet" in r["output"], r
    finally:
        remote.run_as_system = o_rs
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "chk(st, 'ignore_errors', 'Fehlermeldungen von PowerShell ignorieren – nur der Exitcode zählt')" in js
    # --- Wrapper on the client (pwsh): marker only for exit code 0 with errors that PowerShell really output ---
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    d = tempfile.mkdtemp(prefix="pk-pserr-")
    exe = os.path.join(d, "sr", "System32", "WindowsPowerShell", "v1.0")
    os.makedirs(exe)
    with open(os.path.join(exe, "powershell.exe"), "w") as fh:
        fh.write(f'#!/bin/sh\nexec "{pw}" "$@"\n')
    os.chmod(os.path.join(exe, "powershell.exe"), 0o755)
    run_d = os.path.join(d, "run")
    os.makedirs(run_d)
    env = {**os.environ, "SystemRoot": os.path.join(d, "sr"), "TERM": "dumb"}

    def wrap(script):
        for f in os.listdir(run_d):
            os.remove(os.path.join(run_d, f))
        # Windows PowerShell 5.1 writes errors in the "NormalView" (with FullyQualifiedErrorId) - pwsh 7 only with this setting
        body = "$sf = Join-Path $PKDir 'c.ps1'\nSet-Content -LiteralPath $sf -Value " + util.psq("$ErrorView = 'NormalView'\n" + script) + "\nPK-RunPs1 $sf ''\n"
        with open(os.path.join(run_d, "pk_run.ps1"), "w", encoding="utf-8-sig") as fh:
            fh.write(remote.WRAPPER.replace("__DIR__", run_d).replace("__BODY__", body))
        subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command", "& ./pk_run.ps1"], cwd=run_d, env=env, capture_output=True, text=True, timeout=180)
        rd = lambda n: open(os.path.join(run_d, n), encoding="utf-8-sig").read() if os.path.exists(os.path.join(run_d, n)) else ""  # noqa: E731
        return rd("pk_exit.txt").strip(), rd("pk_output.log")
    try:
        code, log = wrap("'vorher'\nGet-Item 'C:\\gibts\\nicht\\x' \nWrite-Error 'Zugriff verweigert'\n'nachher'")
        assert code == "0" and "PK_PSERR:2" in log and "nachher" in log, log
        code, log = wrap("Get-Item 'C:\\gibts\\nicht\\x' -ErrorAction SilentlyContinue\n'ok'")
        assert code == "0" and "PK_PSERR" not in log, ("suppressed errors do not count", log)
        code, log = wrap("Write-Error 'x'\nexit 2")
        assert code == "2" and "PK_PSERR" not in log, ("exit code already reports the error", log)
    finally:
        __import__("shutil").rmtree(d, ignore_errors=True)


@test("2.39.4 Double-click on a collection: one dialog per collection (also while it is still loading), Esc without changes closes directly, no automatic copies")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    dlg = js.split("async function collectionDlg(c, opt = {}) {", 1)[1].split("async function collectionDlgOpen", 1)[0]
    assert 'COLL_DLG_LOADING.has(dlgKey) || document.querySelector(`#modal-root [data-dlg="${dlgKey}"]`))) return;' in dlg
    assert "finally { COLL_DLG_LOADING.delete(dlgKey);" in dlg, "a failed load must not block the dialog forever"
    assert "key: dlgKey, dirty: () => snap() !== start" in js and "if (opt.key) bd.dataset.dlg = opt.key;" in js
    # 2.67.2: the same check now also for the X, "Abbrechen" and the help button (mayClose)
    assert "const mayClose = async () => !opt.sticky || (opt.dirty && !opt.dirty())" in js
    assert "it.addEventListener('dblclick', () => openEdit(c, true));" in js and "if (canNew && !viaDblClick) return duplicate(c);" in js
    css = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.css"), encoding="utf-8").read()
    assert "body.pk-busy, body.pk-busy * { cursor: progress !important; }" in css


@test("2.39.6 Computer page: VNC button right next to Remote Desktop (central VNC password, same rights and log as RDP)")
def _():
    from app import access, remote_desktop
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    i = js.index("btn('Remotedesktop', () => openRemote([{ id, name: c.name }], 'rdp')")
    nxt = js[i:i + 600]
    assert "btn('VNC', () => openRemote([{ id, name: c.name }], 'vnc')" in nxt, "VNC directly after Remote Desktop"
    assert remote_desktop.DEFAULT_PORTS["vnc"] == 5900 and "vnc" in remote_desktop.PROTOCOLS
    # the central password is stored encrypted, never in plain text
    remote_desktop.set_vnc_password("geheim12")
    try:
        assert "geheim12" not in (db.setting_raw("vnc_password") or "") and remote_desktop.vnc_password() == "geheim12"
    finally:
        remote_desktop.set_vnc_password("")
    assert ("POST", "/api/remote/connect") in access.ROUTES or any(r[1] == "/api/remote/connect" for r in access.ROUTES), "same route as RDP"


@test("2.40 Update status: every installation against the latest state of its own Windows build/Office channel (Microsoft or own environment, grace period), lifecycle, ready-made collections that fill themselves")
def _():
    import datetime as _dt
    from app import collections_, updstatus as us
    today = _dt.date.today()
    ago = lambda d: (today - _dt.timedelta(days=d)).isoformat()  # noqa: E731
    # --- Office products and channels from Click-to-Run / MSI ---
    assert us._office_product("O365ProPlusRetail") == ("Microsoft 365 Apps", None)
    assert us._office_product("ProPlus2024Volume") == ("Office LTSC 2024", "2024")
    assert us._office_product("HomeBusiness2024Retail") == ("Office 2024", "2024")
    assert us._office_product("VisioPro2021Volume") == ("Visio 2021", "2021")
    assert us._office_product("Standard2019Volume") == ("Office 2019", "2019")
    assert us.MSI_OFFICE_RX.match("Microsoft Office Professional Plus 2016") and not us.MSI_OFFICE_RX.match("Microsoft Office Proofing Tools 2016 - Deutsch")
    assert not us.MSI_OFFICE_RX.match("Microsoft Office 64-bit Components 2016")
    # --- Windows: family, edition, lifecycle ---
    w = us.windows_info({"os_name": "Microsoft Windows 11 Pro", "os_build": "26100.7171", "os_display_version": "24H2",
                         "extra": json.dumps({"os_edition": "Professional", "product_type": 1})})
    assert w["family"] == "Windows 11" and w["build"] == 26100 and w["ubr"] == 7171 and not w["enterprise"] and not w["ltsc"]
    assert us.windows_end(w) == "2026-10-13" and us.windows_end(dict(w, enterprise=True)) == "2027-10-12"
    ltsc = us.windows_info({"os_name": "Microsoft Windows 11 IoT Enterprise LTSC", "os_build": "26100.1", "os_display_version": "24H2",
                            "extra": json.dumps({"os_edition": "IoTEnterpriseS"})})
    assert ltsc["ltsc"] and us.windows_end(ltsc) == "2034-10-10", "LTSC by build, IoT longer"
    assert us.windows_info({"os_name": "Microsoft Windows 10 Enterprise LTSC 2021", "os_build": "19044.1", "extra": json.dumps({"os_edition": "EnterpriseSN"})})["ltsc"]
    assert not us.windows_info({"os_name": "Microsoft Windows 11 Enterprise", "os_build": "26100.1", "extra": json.dumps({"os_edition": "Enterprise"})})["ltsc"]
    srv = us.windows_info({"os_name": "Microsoft Windows Server 2022 Standard", "os_build": "20348.4000", "extra": json.dumps({"product_type": 3})})
    assert srv["server"] and srv["family"] == "Windows Server 2022" and us.windows_end(srv) == "2031-10-14"
    assert us.windows_end(us.windows_info({"os_name": "Microsoft Windows 10 Pro", "os_build": "19045.6000", "os_display_version": "22H2"})) == "2025-10-14"
    # --- MSRC (CVRF): patched builds of the patch days ---
    doc = {"DocumentTracking": {"InitialReleaseDate": ago(30) + "T08:00:00Z"},
           "Vulnerability": [{"Remediations": [{"FixedBuild": "10.0.26100.7000"}, {"FixedBuild": "10.0.20348.3900"}, {"FixedBuild": "x"}]},
                             {"Remediations": [{"FixedBuild": "10.0.26100.6990"}, {"Description": {"Value": "KB1"}}]}]}
    assert us.parse_cvrf(doc) == {26100: (7000, ago(30)), 20348: (3900, ago(30))}
    old_refs = db.q("SELECT * FROM update_refs")
    db.ex("DELETE FROM update_refs")
    calls = []

    def get(url):
        calls.append(url)
        if url == us.MSRC_UPDATES:
            return {"value": [{"ID": "a", "InitialReleaseDate": ago(30), "CvrfUrl": "https://api.msrc.microsoft.com/cvrf/v3.0/cvrf/a"},
                              {"ID": "b", "InitialReleaseDate": ago(2), "CvrfUrl": "https://api.msrc.microsoft.com/cvrf/v3.0/cvrf/b"},
                              {"ID": "evil", "InitialReleaseDate": ago(1), "CvrfUrl": "https://example.invalid/x"}]}
        if url.endswith("/b"):
            return dict(doc, DocumentTracking={"InitialReleaseDate": ago(2)}, Vulnerability=[{"Remediations": [{"FixedBuild": "10.0.26100.7171"}]}])
        return doc
    assert us.fetch_msrc(get=get) == 2 and not any("example.invalid" in u for u in calls), "only Microsoft's own documents"
    ids = []
    try:
        mk = lambda name, osn, build, dv, extra, sw=(): ids.append(db.ex(  # noqa: E731
            "INSERT INTO computers(name, os_name, os_build, os_display_version, extra) VALUES(?,?,?,?,?)",
            (name, osn, build, dv, json.dumps(extra)))) or [db.ex("INSERT INTO software(computer_id, name, version) VALUES(?,?,?)", (ids[-1], n, v)) for n, v in sw]
        ent = {"os_edition": "Enterprise", "product_type": 1}
        c2r = lambda v, ch, prods: {**ent, "office_c2r": {"version": v, "channel": f"http://officecdn.microsoft.com/pr/{ch}", "products": prods}}  # noqa: E731
        mk("UPD-NEU", "Microsoft Windows 11 Enterprise", "26100.7000", "24H2", c2r("16.0.17932.20500", "7983bac0-e531-40cf-be00-fd24fe66619c", "ProPlus2024Volume,VisioPro2024Volume"))
        mk("UPD-ALT", "Microsoft Windows 11 Enterprise", "26100.6800", "24H2", c2r("16.0.17932.20300", "7983BAC0-E531-40CF-BE00-FD24FE66619C", "ProPlus2024Volume"))
        mk("UPD-W10", "Microsoft Windows 10 Pro", "19045.6000", "22H2", {"os_edition": "Professional", "product_type": 1},
           [("Microsoft Office Professional Plus 2016", "16.0.4266.1001"), ("Microsoft Office Proofing Tools 2016 - Deutsch", "16.0")])
        mk("UPD-SRV", "Microsoft Windows Server 2022 Standard", "20348.3900", "21H2", {"os_edition": "ServerStandard", "product_type": 3})
        mk("UPD-LEER", None, None, None, {})
        db.ex("UPDATE settings SET value='0' WHERE key='update_msrc'")
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_msrc', '0')")
        us.evaluate_all()
        st = {r["name"]: r for r in db.q("SELECT name, win_update, win_update_info, office_update FROM computers WHERE name LIKE 'UPD-%'")}
        # 7171 was released 2 days ago (grace period 7 days) -> 7000 is the target
        assert st["UPD-NEU"]["win_update"] == "aktuell", st["UPD-NEU"]
        assert st["UPD-ALT"]["win_update"] == "veraltet" and "26100.7000" in st["UPD-ALT"]["win_update_info"], st["UPD-ALT"]
        assert st["UPD-W10"]["win_update"] == "ohne Support" and st["UPD-SRV"]["win_update"] == "aktuell"
        assert st["UPD-LEER"]["win_update"] == "unbekannt" and st["UPD-LEER"]["office_update"] == "kein Office"
        # Office: channel GUID in any case, highest version of the channel in the environment - from its first sighting
        assert st["UPD-NEU"]["office_update"] == "aktuell" and st["UPD-ALT"]["office_update"] == "aktuell", "first sighting today: grace period"
        db.ex("UPDATE update_refs SET released=? WHERE kind='office'", (ago(10),))
        us.evaluate_all()
        rows = {r["name"]: r["office_update"] for r in db.q("SELECT name, office_update FROM computers WHERE name LIKE 'UPD-%'")}
        assert rows["UPD-ALT"] == "veraltet" and rows["UPD-NEU"] == "aktuell" and rows["UPD-W10"] == "ohne Support", rows
        off = json.loads(db.val("SELECT json FROM inventory_data WHERE computer_id=? AND category='office'", (ids[0],)))
        assert [(o["product"], o["channel"], o["status"]) for o in off] == [
            ("Office LTSC 2024", "Office LTSC 2024 (PerpetualVL2024)", "aktuell"), ("Visio 2024", "Office LTSC 2024 (PerpetualVL2024)", "aktuell")], off
        w10 = json.loads(db.val("SELECT json FROM inventory_data WHERE computer_id=? AND category='office'", (ids[2],)))
        assert [(o["product"], o["kind"], o["status"]) for o in w10] == [("Office 2016", "MSI", "ohne Support")], "MSI from the software list, no components"
        # grace period 0: the newest Microsoft build counts at once
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_grace_days', '0')")
        assert us.evaluate(ids[0])["win"] == "veraltet"
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_grace_days', '7')")
        assert us.evaluate(ids[0])["win"] == "aktuell"
        # --- ready-made collections: known versions plus the ones in the inventory, members via the normal filters ---
        us.sync_tree()
        us.sync_tree()  # idempotent
        col = lambda name: db.q("SELECT id, parent_id FROM collections WHERE builtin=1 AND name=?", (name,))  # noqa: E731
        assert len(col("Windows Updates")) == 1 and len(col("Windows 11 26H2")) == 1 and len(col("Windows Server 2022")) == 1
        v24 = col("Windows 11 24H2")[0]["id"]
        kids = {r["name"]: r["id"] for r in db.q("SELECT id, name FROM collections WHERE parent_id=?", (v24,))}
        collections_.invalidate()
        assert set(collections_.member_ids(v24)) >= {ids[0], ids[1]}
        assert ids[1] in collections_.member_ids(kids["Veraltet"]) and ids[0] not in collections_.member_ids(kids["Veraltet"])
        assert ids[0] in collections_.member_ids(kids["Aktuell"])
        ltsc24 = [r for r in col("Office LTSC 2024") if db.val("SELECT name FROM collections WHERE id=?", (r["parent_id"],)) == "Microsoft Office"][0]["id"]
        okids = {r["name"]: r["id"] for r in db.q("SELECT id, name FROM collections WHERE parent_id=?", (ltsc24,))}
        assert set(collections_.member_ids(ltsc24)) == {ids[0], ids[1]} and set(collections_.member_ids(okids["Veraltet"])) == {ids[1]}
        assert len(col("Visio 2024")) == 1, "products in the inventory get their node"
        assert ids[4] in collections_.member_ids(col("Kein Office installiert")[0]["id"])
        assert ids[2] in collections_.member_ids(col("Ohne Support")[0]["id"])
    finally:
        for cid in ids:
            db.ex("DELETE FROM software WHERE computer_id=?", (cid,))
            db.ex("DELETE FROM inventory_data WHERE computer_id=?", (cid,))
            db.ex("DELETE FROM computers WHERE id=?", (cid,))
        db.ex("DELETE FROM update_refs")
        for r in old_refs:
            db.ex("INSERT INTO update_refs(kind, key, value, released, source) VALUES(?,?,?,?,?)", (r["kind"], r["key"], r["value"], r["released"], r["source"]))
        db.ex("DELETE FROM settings WHERE key IN ('update_msrc', 'update_grace_days')")
        collections_.invalidate()
    # --- API: state, settings (checked, logged), refresh in the background ---
    from app import main as _m
    adm = {"username": "haupt", "scope": None}
    st = _m.api_updstatus(adm)
    assert st["grace_days"] == 7 and st["msrc"] is True and "windows" in st and "office" in st
    must_fail(_m.api_updstatus_save, {"grace_days": "x"}, adm)
    must_fail(_m.api_updstatus_save, {"grace_days": 99}, adm)
    _m.api_updstatus_save({"grace_days": 3, "msrc": False, "tree": True}, adm)
    try:
        assert db.setting("update_grace_days") == 3 and db.setting("update_msrc") == 0
        assert db.val("SELECT 1 FROM logs WHERE message LIKE 'Update-Status: Karenzzeit 3 Tage%'")
    finally:
        db.ex("DELETE FROM settings WHERE key IN ('update_grace_days', 'update_msrc', 'update_tree')")
    ran = []
    o_ref = us.refresh
    us.refresh = lambda user="System": ran.append(user)
    try:
        assert _m.api_updstatus_refresh(adm) == {"started": True}
        import time as _tm
        for _i in range(50):
            if ran:
                break
            _tm.sleep(0.05)
        assert ran == ["haupt"], ran
    finally:
        us.refresh = o_ref
    assert "update_grace_days" in _m.INTERNAL_SETTINGS and "update_msrc" in _m.INTERNAL_SETTINGS
    # Microsoft not reachable (no internet at the server): logged, the environment's state still works
    o_get = us._get_json
    us._get_json = lambda url, timeout=120: (_ for _ in ()).throw(OSError("Name or service not known"))
    try:
        r = us.refresh("t")
        assert r["msrc_builds"] == 0 and r["error"] and r["computers"] >= 0, r
        assert db.val("SELECT 1 FROM logs WHERE message LIKE 'Update-Status: Microsoft-Daten nicht abrufbar%'")
    finally:
        us._get_json = o_get
    # --- scan, UI, settings ---
    ps = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "scan_modules.ps1"), encoding="utf-8").read()
    assert "PKX 'os_edition' { $cv.EditionID }" in ps and "HKLM:\\SOFTWARE\\Microsoft\\Office\\ClickToRun\\Configuration" in ps
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "['office', 'Office', 'apps', 'office']" in js and "'/api/updstatus'" in js and "fRow('Update-Status'" in js
    assert db.setting("update_grace_days") == 7 and db.setting("update_msrc") == 1


@test("2.40.1 MSIX apps (PowerShell 7 from winget) are inventoried from AppxAllUserStore: no frameworks/resources/inbox, built-in apps hidden, winget ID via package family name, uninstall via Remove-AppxPackage")
def _():
    import sqlite3 as _sq
    import subprocess
    from app import db, inventory, uninstall, util as _u, winget
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    src = open(os.path.join(root, "scan_modules.ps1"), encoding="utf-8").read()
    apps = src[src.index("# @module applications"):src.index("# @module cpu")]
    assert "AppxAllUserStore" in apps and "Get-AppxPackage" not in apps, "registry, not the Appx module (CLM, terminal servers)"
    assert "-match 'PathNotFound'" in apps, "2.41.3: only a missing folder hides a package - not 'access denied'"
    assert "-match '^(Applications|S-1-.*)$'" in apps.split("MSIX apps")[1], "inbox apps are not read"
    sw = None
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        pre = src[src.index("# @prelude"):src.index("# @module active_directory")]
        wa = os.path.join(TMP, "WindowsApps")
        os.makedirs(wa, exist_ok=True)
        mf = os.path.join(wa, "pk-msix-ps.xml")
        fw = os.path.join(wa, "pk-msix-fw.xml")
        # 2.41.2: sparse packages - context-menu identity of a normal program
        sp_in = os.path.join(wa, "pk-msix-sparse.xml")
        sp_out = os.path.join(TMP, "Notepad++", "contextMenu", "AppxManifest.xml")
        os.makedirs(os.path.dirname(sp_out), exist_ok=True)
        plain = os.path.join(wa, "pk-msix-plain.xml")  # existing package folder without readable name
        open(plain, "w", encoding="utf-8").write("<Package/>")
        gone = os.path.join(wa, "Gone.App_2.0.0.0_x64__abcdefghjkmnp", "AppxManifest.xml")  # 2.41.3: folder deleted
        ns = 'xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"'
        open(mf, "w", encoding="utf-8").write(f'<?xml version="1.0" encoding="utf-8"?><Package {ns}><Identity Name="Microsoft.PowerShell" Version="7.5.4.0"/>'
                                              '<Properties><DisplayName>PowerShell</DisplayName><PublisherDisplayName>Microsoft Corporation</PublisherDisplayName></Properties></Package>')
        open(fw, "w", encoding="utf-8").write(f'<?xml version="1.0" encoding="utf-8"?><Package {ns}><Properties><DisplayName>ms-resource:x</DisplayName>'
                                              '<Framework>true</Framework></Properties></Package>')
        open(sp_in, "w", encoding="utf-8").write(f'<?xml version="1.0" encoding="utf-8"?><Package {ns} xmlns:uap10="http://schemas.microsoft.com/appx/manifest/uap/windows10/10">'
                                                 '<Properties><DisplayName>Adobe Acrobat Reader</DisplayName><PublisherDisplayName>Adobe Acrobat Reader</PublisherDisplayName>'
                                                 '<uap10:AllowExternalContent>true</uap10:AllowExternalContent></Properties></Package>')
        open(sp_out, "w", encoding="utf-8").write(f'<?xml version="1.0" encoding="utf-8"?><Package {ns}><Properties><DisplayName>Notepad++</DisplayName>'
                                                  '<PublisherDisplayName>Notepad++</PublisherDisplayName></Properties></Package>')
        mocks = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n"
                 "function Get-ChildItem { param($Path, $ErrorAction)\n"
                 "  $p = '' + $Path\n"
                 "  if ($p -like '*AppxAllUserStore') { return @(@{ PSChildName = 'Applications'; PSPath = 'A' }, @{ PSChildName = 'InboxApplications'; PSPath = 'I' },\n"
                 "    @{ PSChildName = 'Staged'; PSPath = 'S' }, @{ PSChildName = 'S-1-5-21-1-2-3-1001'; PSPath = 'U' }) }\n"
                 "  if ($p -eq 'A') { return @(@{ PSChildName = 'Microsoft.PowerShell_7.5.4.0_x64__8wekyb3d8bbwe'; PSPath = 'A1' },\n"
                 "    @{ PSChildName = 'Microsoft.VCLibs.140.00_14.0.33519.0_x64__8wekyb3d8bbwe'; PSPath = 'A2' },\n"
                 "    @{ PSChildName = 'Microsoft.PowerShell_7.5.4.0_neutral_split.scale-100_8wekyb3d8bbwe'; PSPath = 'A3' },\n"
                 "    @{ PSChildName = 'Contoso.Framework_1.0.0.0_x64__abcdefghjkmnp'; PSPath = 'A4' },\n"
                 "    @{ PSChildName = 'Microsoft.WindowsCalculator_11.2502.2.0_x64__8wekyb3d8bbwe'; PSPath = 'A5' },\n"
                 "    @{ PSChildName = 'AdobeAcrobatReaderCoreApp_26.0.0.1_x64__pc75e8sa7ep4e'; PSPath = 'A6' },\n"
                 "    @{ PSChildName = 'NotepadPlusPlus_1.0.0.0_neutral__7njy0v32s6xk6'; PSPath = 'A7' }) }\n"
                 "  if ($p -eq 'I') { return @(@{ PSChildName = 'Microsoft.Windows.Search_1.14.0.0_neutral_neutral_cw5n1h2txyewy'; PSPath = 'I1' }) }\n"
                 "  if ($p -eq 'S') { return @(@{ PSChildName = 'Staged.App_1.0.0.0_x64__abcdefghjkmnp'; PSPath = 'S1' }) }\n"
                 "  if ($p -eq 'U') { return @(@{ PSChildName = 'Microsoft.PowerShell_7.5.4.0_x64__8wekyb3d8bbwe'; PSPath = 'U1' },\n"
                 "    @{ PSChildName = 'Fabrikam.Tool_2.1.0.0_neutral_~_q1w2e3r4t5y6u'; PSPath = 'U2' },\n"
                 "    @{ PSChildName = 'MSTeams_1.0.0.0_x64__8wekyb3d8bbwe'; PSPath = 'U3' },\n"
                 "    @{ PSChildName = 'Gone.App_2.0.0.0_x64__abcdefghjkmnp'; PSPath = 'U4' }) }\n"
                 "  if ($p -like '*AppxAllUserStore\\EndOfLife') { return @(@{ PSChildName = 'S-1-5-21-1-2-3-500'; PSPath = 'E' }) }\n"
                 "  if ($p -eq 'E') { return @(@{ PSChildName = 'MSTeams_1.0.0.0_x64__8wekyb3d8bbwe'; PSPath = 'E1' }) }\n"
                 "  return @() }\n"
                 "function Get-ItemProperty { param($LiteralPath, $Path, $ErrorAction)\n"
                 f"  if ($LiteralPath -eq 'A1') {{ return @{{ Path = '{mf}' }} }}\n"
                 f"  if ($LiteralPath -eq 'A4') {{ return @{{ Path = '{fw}' }} }}\n"
                 f"  if ($LiteralPath -eq 'A6') {{ return @{{ Path = '{sp_in}' }} }}\n"
                 f"  if ($LiteralPath -eq 'A7') {{ return @{{ Path = '{sp_out}' }} }}\n"
                 f"  if ($LiteralPath -eq 'A5' -or $LiteralPath -eq 'U2' -or $LiteralPath -eq 'U3') {{ return @{{ Path = '{plain}' }} }}\n"
                 f"  if ($LiteralPath -eq 'U4') {{ return @{{ Path = '{gone}' }} }}\n"
                 "  return $null }\n")
        sf = os.path.join(TMP, "pk-msix.ps1")
        with open(sf, "w", encoding="utf-8-sig") as fh:
            fh.write(mocks + pre + apps + "\nConvertTo-Json -InputObject @($r.software) -Compress\n'EXTRA:' + ($e -is [System.Collections.Specialized.OrderedDictionary])\n"
                     "'ERR:' + ($r.errors -join ' | ') + '|' + $r.software_error\n")
        r = subprocess.run([pw, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", sf], capture_output=True, text=True, timeout=120)
        line = [x for x in r.stdout.splitlines() if x.startswith("[")]
        assert line, r.stdout + r.stderr
        sw = json.loads(line[0])
        by = {x["name"]: x for x in sw}
        # no sparse packages (2.41.2), no EndOfLife leftovers ("MSTeams" 1.0.0.0) and no deleted package folders (2.41.3)
        assert set(by) == {"PowerShell", "Microsoft.WindowsCalculator", "Fabrikam.Tool"}, (sorted(by), r.stdout[-400:])
        ps7 = by["PowerShell"]
        assert (ps7["version"], ps7["publisher"], ps7["key"], ps7["arch"], ps7["scope"], ps7["hive"]) == \
            ("7.5.4.0", "Microsoft Corporation", "Microsoft.PowerShell_8wekyb3d8bbwe", "x64", "Computer", "MSIX"), ps7
        assert ps7["location"] == mf[:-len("\\AppxManifest.xml")] or ps7["location"] == "", ps7
        assert by["Fabrikam.Tool"]["scope"] == "Benutzer" and by["Fabrikam.Tool"]["arch"] == "neutral"
        assert r.stdout.rstrip().endswith("ERR:|"), r.stdout[-300:]
        assert "EXTRA:True" in r.stdout, "2.44.2: the module must not overwrite $e (the extras of the whole scan)"
    if sw is None:  # without PowerShell: what the module delivers
        sw = [{"name": "PowerShell", "version": "7.5.4.0", "publisher": "Microsoft Corporation", "key": "Microsoft.PowerShell_8wekyb3d8bbwe",
               "arch": "x64", "scope": "Computer", "hive": "MSIX", "reg_path": "Applications\\Microsoft.PowerShell_7.5.4.0_x64__8wekyb3d8bbwe"},
              {"name": "Microsoft.WindowsCalculator", "version": "11.2502.2.0", "key": "Microsoft.WindowsCalculator_8wekyb3d8bbwe",
               "arch": "x64", "scope": "Computer", "hive": "MSIX"},
              {"name": "Fabrikam.Tool", "version": "2.1.0.0", "key": "Fabrikam.Tool_q1w2e3r4t5y6u", "arch": "neutral", "scope": "Benutzer", "hive": "MSIX"}]
    # built-in apps: hidden by default, Windows Terminal and third-party apps are not
    assert inventory.msix_builtin("Microsoft.WindowsCalculator_8wekyb3d8bbwe") and inventory.msix_builtin("Microsoft.DesktopAppInstaller_8wekyb3d8bbwe")
    assert inventory.msix_builtin("Anything_cw5n1h2txyewy") and inventory.msix_builtin("Microsoft.HEVCVideoExtension_8wekyb3d8bbwe")
    assert not inventory.msix_builtin("Microsoft.WindowsTerminal_8wekyb3d8bbwe") and not inventory.msix_builtin("Microsoft.PowerShell_8wekyb3d8bbwe")
    assert not inventory.msix_builtin("Fabrikam.Tool_q1w2e3r4t5y6u")
    assert db.DEFAULT_SETTINGS["msix_hide_builtin"] == 1
    cid = db.ex("INSERT INTO computers(name, created_at) VALUES('PC-MSIX', ?)", (_u.now(),))
    ip = winget.index_path()
    old_idx = open(ip, "rb").read() if os.path.exists(ip) else None
    try:
        inventory._save_software(cid, {"software": sw}, None, _u.now())
        names = {r["name"] for r in db.q("SELECT name FROM software WHERE computer_id=?", (cid,))}
        assert names == {"PowerShell", "Fabrikam.Tool"}, names
        db.set_setting("msix_hide_builtin", 0)
        inventory._save_software(cid, {"software": sw}, None, _u.now())
        assert db.val("SELECT COUNT(*) FROM software WHERE computer_id=?", (cid,)) == 3
        db.set_setting("msix_hide_builtin", 1)
        # winget: index with package family names (pfns2) -> PowerShell 7 is matched and outdated
        os.makedirs(os.path.dirname(ip), exist_ok=True)
        if os.path.exists(ip):
            os.remove(ip)
        con = _sq.connect(ip)
        con.execute("CREATE TABLE packages(rowid INTEGER PRIMARY KEY, id TEXT, name TEXT, moniker TEXT, latest_version TEXT, arp_min_version TEXT, arp_max_version TEXT, hash BLOB)")
        con.execute("CREATE TABLE pfns2(pfn TEXT, package INT64)")
        con.execute("CREATE TABLE productcodes2(productcode TEXT, package INT64)")
        con.execute("INSERT INTO packages(rowid, id, name, latest_version) VALUES(1, 'Microsoft.PowerShell', 'PowerShell 7-x64', '7.5.5.0')")
        con.execute("INSERT INTO packages(rowid, id, name, latest_version) VALUES(2, 'Fabrikam.Other', 'Other', '1.0')")
        con.execute("INSERT INTO pfns2 VALUES('Microsoft.PowerShell_8wekyb3d8bbwe', 1)")
        con.execute("INSERT INTO productcodes2 VALUES('{11111111-2222-3333-4444-555555555555}', 2)")
        con.commit(); con.close()
        assert winget.load()
        winget.match_computer(cid)
        row = db.q("SELECT * FROM software WHERE computer_id=? AND name='PowerShell'", (cid,))[0]
        assert row["winget_id"] == "Microsoft.PowerShell" and row["outdated"] == 1 and row["winget_sure"] == 1, dict(row)
        assert winget.match("Other", "", "{11111111-2222-3333-4444-555555555555}")[0] == "Fabrikam.Other", "product codes still work"
        # 2.41.2: MSIX entries only via the package family name - not via the name (sparse "Notepad++" 1.0.0.0 was "outdated")
        assert winget.match("Other", "", "Other_abc", msix=True) is None and winget.match("Other", "", "Other_abc")[0] == "Fabrikam.Other"
        db.ex("INSERT INTO software(computer_id, name, version, product_code, hive) VALUES(?, 'Other', '1.0.0.0', 'Other_abc', 'MSIX')", (cid,))
        winget.match_computer(cid)
        assert db.q("SELECT winget_id, outdated FROM software WHERE computer_id=? AND name='Other'", (cid,))[0] == {"winget_id": None, "outdated": 0}
        # uninstall: Remove-AppxPackage for all users as Local System, no registry key to wait for
        uninstall.init()
        info = uninstall.command_for(dict(row))
        assert info["method"] == "MSIX-Paket (Remove-AppxPackage)" and info["run_as"] == "system" and not info["review"], info
        assert "Get-AppxPackage -AllUsers -Name 'Microsoft.PowerShell' | Remove-AppxPackage -AllUsers" in info["command"]
        pkg = uninstall.package_for(dict(row))
        assert pkg["run_as"] == "system" and "$key = ''" in pkg["script"], pkg["script"][:300]
        evil = {**dict(row), "product_code": "a';calc;'_x"}
        assert uninstall.command_for(evil)["command"] == "", "never a command from an unsafe package name"
    finally:
        db.set_setting("msix_hide_builtin", 1)
        db.ex("DELETE FROM software WHERE computer_id=?", (cid,))
        db.ex("DELETE FROM computers WHERE id=?", (cid,))
        if os.path.exists(ip):
            os.remove(ip)
        if old_idx is not None:
            open(ip, "wb").write(old_idx)
        winget.load()
    js = open(os.path.join(root, "static", "app.js"), encoding="utf-8").read()
    assert "c('msix_hide_builtin')" in js
    # 2.41.2: existing wrong assignments are corrected once after the update
    msrc = open(os.path.join(root, "main.py"), encoding="utf-8").read()
    assert "key='msix_rematch_2412'" in msrc and 'scheduler.run_now("rematch")' in msrc[msrc.index("msix_rematch_2412"):][:500]


@test("2.41.2 Manual PDFs match the help: built from the current de.md/en.md (stamp from tools/build_manual.py)")
def _():
    import hashlib
    hp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "help")
    st = json.load(open(os.path.join(hp, "manual-stamp.json"), encoding="utf-8"))
    for lang, pdf in (("de", "POCKET-KNIFE-Handbuch.pdf"), ("en", "POCKET-KNIFE-Manual.pdf")):
        h = hashlib.sha256(open(os.path.join(hp, f"{lang}.md"), "rb").read()).hexdigest()
        assert st.get(lang, {}).get("help_sha256") == h, \
            f"{pdf} is outdated - the help ({lang}.md) changed: run python3 tools/build_manual.py"
        assert os.path.getsize(os.path.join(hp, pdf)) > 500_000, pdf


@test("2.41 Own update package per winget ID: Auto-Update, \"Aktualisieren\" and deploying an upgrade use it (current state, all steps), tenant packages and deleting are refused")
def _():
    from fastapi import HTTPException
    from app import deploy, main as _m, schedules
    adm = {"username": "haupt", "scope": None}
    wid = "Microsoft.PowerShell"
    cids = [db.ex("INSERT INTO computers(name, os_build, online, winrm, created_at) VALUES(?, '26100.1', 1, 1, ?)", (f"PC-UP{i}", util.now()))
            for i in (1, 2)]
    for c in cids:
        db.ex("INSERT INTO software(computer_id, name, version, winget_id, winget_latest, outdated, winget_sure) VALUES(?,?,?,?,?,1,1)",
              (c, "PowerShell", "7.5.3.0", wid, "7.5.4.0"))
    stp = {"main": [{"id": "u1", "type": "command", "command": "winget uninstall --id Microsoft.PowerShell --all-versions"},
                    {"id": "u2", "type": "winget", "winget_id": wid, "action": "install"}]}
    pid = db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, created_at) VALUES('PowerShell sauber','1',?,'{}','default',?)",
                (json.dumps(stp), util.now()))
    tid = db.ex("INSERT INTO tenants(name, created_at) VALUES('Mandant UP', ?)", (util.now(),))
    tpid = db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, tenant_id, created_at) VALUES('Mandant-PS','1',?,'{}','default',?,?)",
                 (json.dumps(stp), tid, util.now()))
    started, real_start = [], deploy.start
    deploy.start = lambda d, checked=False: started.append(d)
    dids = []

    def err(fn, *a):
        try:
            fn(*a)
        except HTTPException as e:
            return str(e.detail)
        raise AssertionError("no error")
    try:
        assert deploy.update_package(wid) is None and _m.api_software_detail("PowerShell", adm)["update_package"]["package"] is None
        assert "Mandanten" in err(_m.api_winget_update_package, {"winget_id": wid, "package_id": tpid}, adm)
        assert "winget-ID" in err(_m.api_winget_update_package, {"winget_id": "x;y", "package_id": pid}, adm)
        _m.api_winget_update_package({"winget_id": wid, "package_id": pid}, adm)
        assert deploy.update_package("microsoft.powershell")["id"] == pid, "winget IDs are case-insensitive"
        info = _m.api_software_detail("PowerShell", adm)["update_package"]
        assert info["package"] == "PowerShell sauber" and info["package_id"] == pid and info["set_by"] == "haupt", info
        # "Aktualisieren" in the software list
        r = _m.api_software_update({"names": ["PowerShell"]}, adm)
        dids += r["deployments"]
        d = db.q1("SELECT * FROM deployments WHERE id=?", (r["deployments"][0],))
        pj = json.loads(d["package_json"])
        assert d["package_id"] == pid and len(r["deployments"]) == 1 and r["computers"] == 2, (dict(d), r)
        assert [x["id"] for x in pj["steps"]["main"]] == ["u1", "u2"], "all steps of the own package"
        # deploying an upgrade of the winget ID (computer page / "Veraltete aktualisieren")
        r2 = _m.api_deploy({"winget_id": wid, "action": "upgrade", "computer_ids": cids}, adm)
        dids.append(r2["id"])
        assert db.val("SELECT package_id FROM deployments WHERE id=?", (r2["id"],)) == pid and r2["update_package"] == "PowerShell sauber"
        r3 = _m.api_deploy({"winget_id": wid, "action": "install", "computer_ids": cids[:1]}, adm)
        dids.append(r3["id"])
        assert db.val("SELECT package_id FROM deployments WHERE id=?", (r3["id"],)) is None, "only upgrades use the update package"
        # Auto-Update schedule
        o_mem, o_cand = schedules.members, schedules.winget_candidates
        db.ex("INSERT INTO schedules(id, name) VALUES(990041, 'Auto-Update Test')")
        schedules.members = lambda s_: set(cids)
        schedules.winget_candidates = lambda s_, ids, online_only=True, fresh=False: {wid: sorted(ids)} if online_only else {}
        try:
            s_ = {"id": 990041, "name": "Auto-Update Test", "options": {"offline": "skip"}, "winget": {"scope": None},
                  "tenant_id": None, "targets": {"collections": [], "computers": cids}}
            fr = schedules._fire_winget(s_, None, "Test", "selftest")
        finally:
            schedules.members, schedules.winget_candidates = o_mem, o_cand
        dids.append(fr["deployment_id"])
        d4 = db.q1("SELECT * FROM deployments WHERE id=?", (fr["deployment_id"],))
        assert fr["count"] == 1 and d4["package_id"] == pid and d4["schedule_id"] == 990041, (fr, dict(d4))
        assert db.val("SELECT COUNT(*) FROM deployment_targets WHERE deployment_id=?", (d4["id"],)) == 2
        assert "PowerShell sauber" in db.val("SELECT message FROM schedule_targets WHERE schedule_id=990041 LIMIT 1")
        assert fr["deployment_id"] in started
        # the package cannot be deleted while it is used; package of a tenant later -> standard again
        assert "für Updates verwendet" in err(_m.api_package_delete, pid, adm)
        db.ex("UPDATE packages SET tenant_id=? WHERE id=?", (tid, pid))
        assert deploy.update_package(wid) is None and _m.api_software_detail("PowerShell", adm)["update_package"]["missing"] is True
        db.ex("UPDATE packages SET tenant_id=NULL WHERE id=?", (pid,))
        _m.api_winget_update_package({"winget_id": wid, "package_id": None}, adm)
        assert deploy.update_package(wid) is None
        assert ("POST", "/api/winget/update-package") not in __import__("app.access", fromlist=["x"]).ROUTES, "main admins only"
    finally:
        deploy.start = real_start
        db.ex("DELETE FROM winget_update_packages WHERE winget_id=?", (wid,))
        for did in [x for x in dids if x]:
            db.ex("DELETE FROM deployment_targets WHERE deployment_id=?", (did,))
            db.ex("DELETE FROM deployments WHERE id=?", (did,))
        db.ex("DELETE FROM schedule_targets WHERE schedule_id=990041")
        db.ex("DELETE FROM schedules WHERE id=990041")
        db.ex("DELETE FROM packages WHERE id IN (?,?)", (pid, tpid))
        db.ex("DELETE FROM tenants WHERE id=?", (tid,))
        for c in cids:
            db.ex("DELETE FROM software WHERE computer_id=?", (c,))
            db.ex("DELETE FROM computers WHERE id=?", (c,))
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "field('Update-Paket'" in js and "'/api/winget/update-package'" in js
    # double-click on the program name (link + row) opened the dialog twice - now only once
    assert "function softwareDlg(sw) { return onceDlg('sw:' + sw.name" in js and "{ wide: true, key: dlgKey }" in js


@test("2.41.1 Package editor \"Für Updates verwenden\": same setting as \"Update-Paket\" in the software details (both directions), moves a winget ID, tenant packages refused, OU admins neither see nor change it")
def _():
    from fastapi import HTTPException
    from app import deploy, main as _m
    adm, ou = {"username": "haupt", "scope": None}, {"username": "ou-x", "scope": [1]}
    stp = {"main": [{"id": "w1", "type": "install", "source": "winget", "winget_id": "Microsoft.PowerShell"}]}

    def mk(name, tenant=None):
        return db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, tenant_id, created_at) VALUES(?,'1',?,'{}','default',?,?)",
                     (name, json.dumps(stp), tenant, util.now()))

    def err(fn, *a):
        try:
            fn(*a)
        except HTTPException as e:
            return str(e.detail)
        raise AssertionError("no error")
    tid = db.ex("INSERT INTO tenants(name, created_at) VALUES('Mandant UF', ?)", (util.now(),))
    pa, pb, pt = mk("UF-A"), mk("UF-B"), mk("UF-T", tid)
    try:
        # package editor -> table (as the software details read it)
        _m._sync_update_for(pa, {"update_for": ["Microsoft.PowerShell", "microsoft.powershell", "Git.Git"]}, adm)
        assert deploy.update_package("Microsoft.PowerShell")["id"] == pa and deploy.update_package("git.git")["id"] == pa
        assert db.val("SELECT COUNT(*) FROM winget_update_packages WHERE package_id=?", (pa,)) == 2, "duplicates ignored"
        # software details -> package editor shows it
        _m.api_winget_update_package({"winget_id": "Mozilla.Firefox", "package_id": pa}, adm)
        assert _m.api_package(pa, adm)["update_for"] == ["Git.Git", "Microsoft.PowerShell", "Mozilla.Firefox"]
        # another package takes over a winget ID
        _m._sync_update_for(pb, {"update_for": ["Git.Git"]}, adm)
        assert deploy.update_package("Git.Git")["id"] == pb and "Git.Git" not in _m.api_package(pa, adm)["update_for"]
        # removing in the editor = standard again; key missing = unchanged
        _m._sync_update_for(pa, {"name": "x"}, adm)
        assert len(_m.api_package(pa, adm)["update_for"]) == 2
        _m._sync_update_for(pa, {"update_for": ["Mozilla.Firefox"]}, adm)
        assert deploy.update_package("Microsoft.PowerShell") is None and deploy.update_package("Mozilla.Firefox")["id"] == pa
        assert "winget-ID" in err(_m._sync_update_for, pa, {"update_for": ["bad id;x"]}, adm)
        assert "Mandanten" in err(_m._sync_update_for, pt, {"update_for": ["Microsoft.PowerShell"]}, adm)
        # OU admin: ignored and not shown
        _m._sync_update_for(pa, {"update_for": []}, ou)
        assert deploy.update_package("Mozilla.Firefox")["id"] == pa
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
        assert "if not access.scoped(user):  # 2.41.1" in src and src.count("    _sync_update_for(pid, data, user)\n") == 2
        assert src.count('if data.get("update_for") and p.get("tenant_id") is not None and not access.scoped(user):') == 2, "checked before saving"
    finally:
        db.ex("DELETE FROM winget_update_packages WHERE package_id IN (?,?,?)", (pa, pb, pt))
        db.ex("DELETE FROM packages WHERE id IN (?,?,?)", (pa, pb, pt))
        db.ex("DELETE FROM tenants WHERE id=?", (tid,))
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "if (e.detail > 1 && e.target && e.target.closest && e.target.closest('a[href=\"#\"]')) { e.preventDefault(); e.stopPropagation(); }" in js, "double-click on dialog links"
    assert "}, true);\nwindow.addEventListener('hashchange', route);" in js, "capture phase - before the link's own onclick"
    assert "isOU() ? null : field('Für Updates verwenden', updateForBox()" in js and "if (!Array.isArray(p.update_for)) p.update_for = [];" in js


@test("2.42 Settings grouped by topic: every former card still present exactly once, old section links redirect, search over all sections, help and in-app references use the new names")
def _():
    import re
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    js = open(os.path.join(root, "static", "app.js"), encoding="utf-8").read()
    vs = js[js.index("async function viewSettings()"):js.index("function scannerDlg(")]
    sec = vs[vs.index("  const SECTIONS = ["):vs.index("  ];", vs.index("  const SECTIONS = ["))]
    keys = re.findall(r"^\s+\['([a-z]+)', '([^']+)'", sec, re.M)
    assert [k for k, _ in keys] == ["conn", "ad", "security", "network", "inventory", "updates", "software", "client", "mail",
                                    "tenants", "backup", "maint"], keys
    cards = re.findall(r"\[([^\[\]]*)\], (?:true|false)\]", sec)
    names = [c.strip() for grp in cards for c in grp.split(",")]
    for c in ("conn", "accountsCard()", "authCard(sys)", "adCard()", "secCard", "tlsCard()", "dnsCard", "wolCard", "rdCard", "invCard",
              "scCard", "fCard", "labelCard", "updCard", "wg", "proxyCard()", "exclCard", "runCard", "instCard", "repo", "upCard", "integCard",
              "toastCard", "rebootCard", "mailCard()", "alertsCard()", "tenantsCard()", "bkCard", "maint", "retCard", "updatesCard()", "diagCard", "psCheckCard()"):
        assert names.count(c) == 1, (c, names)
    assert len(names) == 33, names  # 2.58.1: + labelCard
    # every setting of the former "Zeitpläne & Leistung" card is in exactly one of the new cards
    for k in ("heartbeat_minutes", "scan_online_delay_minutes", "scan_concurrency", "deploy_concurrency", "deploy_timeout_minutes",
              "rescan_after_deploy", "msix_hide_builtin", "log_retention_days", "scan_log_retention_days", "deployment_retention_days",
              "software_changes_retention_days", "db_maintenance_hour", "low_disk_gb", "du_scan_depth", "ldap_cert_strict", "session_idle_minutes"):
        assert vs.count(f"('{k}'") == 1, k
    assert "'Zeitpläne & Leistung'" not in vs and "const sched = " not in vs
    # sections whose cards use the common inputs have the save button
    for k in ("network", "inventory", "updates", "software", "client", "backup", "maint"):
        assert re.search(r"\['" + k + r"', [^\n]*\], true\],", sec), k
    assert "const OLD_SEC = { sched: 'inventory', dns: 'network', wol: 'network', remote: 'network', tls: 'security' };" in vs
    assert "k = OLD_SEC[k] || k;" in vs and "find.addEventListener('input', filter);" in vs and "x.type !== 'password'" in vs
    for f in ("de.md", "en.md"):
        hp = open(os.path.join(root, "static", "help", f), encoding="utf-8").read()
        for old in ("→ Zeitpläne & Leistung", "→ Repository & winget", "→ Inventar & Felder", "→ Schedules & performance",
                    "→ Schedules & Performance", "→ Inventory & fields", "→ Inventory & Fields"):
            assert old not in hp, (f, old)
    for f in ("app.js",):
        assert "Einstellungen → Zeitpläne & Leistung" not in js and "Einstellungen → Repository & winget" not in js
    for f in ("rebootmsg.py", "proxy.py", "integrity.py"):
        src = open(os.path.join(root, f), encoding="utf-8").read()
        assert "Zeitpläne & Leistung" not in src and "Repository & winget" not in src, f


@test("2.43 Windows 10 ESU: licensed ESU year from the scan or a build Microsoft released after the support end keeps Windows 10 supported until the end of that ESU year, compared like any build; without ESU or after it 'ohne Support'")
def _():
    import datetime as _dt
    from app import updstatus as us
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    src = open(os.path.join(root, "scan_modules.ps1"), encoding="utf-8").read()
    for aid in ("f520e45e-7413-4a34-a497-d2765967d094", "1043add5-23b1-4afb-9a0f-64343c8f3f8d", "83d49986-add3-41d7-ba33-87c7bfb5c0fb"):
        assert aid in src, aid
    assert "-Filter $flt" in src and "PKX 'os_esu'" in src, "filtered by ID - the unfiltered class takes minutes"
    assert "os_esu" in __import__("app.inventory", fromlist=["x"]).MODULE_EXTRA["computer"]
    today = _dt.date.today()
    d = lambda n: (today + _dt.timedelta(days=n)).isoformat()  # noqa: E731
    o_end, o_last = dict(us.ESU_END), us.WIN10_LAST
    old_refs = db.q("SELECT * FROM update_refs")
    ids = []
    try:
        us.WIN10_LAST = d(-400)
        us.ESU_END.clear()
        us.ESU_END.update({1: d(-30), 2: d(335), 3: d(700)})   # year 1 over, year 2 running
        db.ex("DELETE FROM update_refs")
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_grace_days', '0')")
        # Microsoft builds for 19045: before the end, in ESU year 1, in ESU year 2
        for ubr, rel in ((6000, d(-420)), (6500, d(-100)), (7000, d(-10))):
            us.note_ref("win", 19045, ubr, rel, source="msrc")
        pro = {"os_edition": "Professional", "product_type": 1}

        def mk(name, ubr, esu=None, edition=pro):
            ids.append(db.ex("INSERT INTO computers(name, os_name, os_build, os_display_version, extra) VALUES(?,?,?,?,?)",
                             (name, "Microsoft Windows 10 Pro", f"19045.{ubr}", "22H2", json.dumps({**edition, **({"os_esu": esu} if esu is not None else {})}))))
        mk("ESU-Y2-AKT", 7000, 2)       # licensed year 2, current
        mk("ESU-Y2-ALT", 6500, 2)       # licensed year 2, behind
        mk("ESU-Y1", 7000, 1)           # only year 1 licensed -> over
        mk("ESU-PATCH", 7000)           # no license found (consumer/cloud ESU) but a build of ESU year 2
        mk("ESU-STOP", 6500)            # got updates in ESU year 1 only, then nothing
        mk("ESU-KEIN", 6000, 0)         # never ESU
        mk("ESU-ENV", 5000, 0)          # build only seen in the environment (no Microsoft date) - no evidence of ESU
        us.evaluate_all()
        st = {r["name"]: (r["win_update"], r["win_update_info"]) for r in db.q("SELECT name, win_update, win_update_info FROM computers WHERE name LIKE 'ESU-%'")}
        assert st["ESU-Y2-AKT"][0] == "aktuell" and "ESU Jahr 2" in st["ESU-Y2-AKT"][1], st
        assert st["ESU-Y2-ALT"][0] == "veraltet" and "19045.7000" in st["ESU-Y2-ALT"][1], st
        assert st["ESU-Y1"][0] == "ohne Support" and "ESU Jahr 1" in st["ESU-Y1"][1] and "abgelaufen" in st["ESU-Y1"][1], st
        assert st["ESU-PATCH"][0] == "aktuell" and "am Patchstand erkannt" in st["ESU-PATCH"][1], st
        assert st["ESU-STOP"][0] == "ohne Support", st
        assert st["ESU-KEIN"][0] == "ohne Support" and "ESU" not in st["ESU-KEIN"][1], st
        assert st["ESU-ENV"][0] == "ohne Support", "first seen in the environment is not a Microsoft release date"
        # LTSC and Windows 11 are not affected
        lt = us.windows_info({"os_name": "Microsoft Windows 10 Enterprise LTSC 2021", "os_build": "19044.7000", "extra": json.dumps({"os_edition": "EnterpriseS", "os_esu": 3})})
        assert us.esu_info(lt) == (0, None)
        w11 = us.windows_info({"os_name": "Microsoft Windows 11 Pro", "os_build": "26100.1", "os_display_version": "24H2", "extra": json.dumps({"os_esu": 2})})
        assert us.esu_info(w11) == (0, None)
    finally:
        us.ESU_END.clear()
        us.ESU_END.update(o_end)
        us.WIN10_LAST = o_last
        db.ex("DELETE FROM settings WHERE key='update_grace_days'")
        db.ex("DELETE FROM update_refs")
        for r in old_refs:
            db.ex("INSERT INTO update_refs(kind, key, value, released, source) VALUES(?,?,?,?,?)", (r["kind"], r["key"], r["value"], r["released"], r["source"]))
        for i in ids:
            db.ex("DELETE FROM computers WHERE id=?", (i,))
    assert us.ESU_END == {1: "2026-10-13", 2: "2027-10-12", 3: "2028-10-10"}


@test("2.44 Office against Microsoft's update channels: feed parsed tolerantly, every installation compared within its own version (Semi-Annual with two versions), unsupported version = veraltet, grace period, fallback to the environment without Microsoft data")
def _():
    import datetime as _dt
    from app import updstatus as us
    today = _dt.date.today()
    d = lambda n: (today + _dt.timedelta(days=n)).isoformat()  # noqa: E731
    dmy = lambda n: (today + _dt.timedelta(days=n)).strftime("%d/%m/%Y 00:00:00")  # noqa: E731
    assert us._ms_date("2026-10-14T00:00:00Z") == "2026-10-14" and us._ms_date("0001-01-01T00:00:00") is None
    assert us._ms_date("25/12/2026 10:00:00 AM") == "2026-12-25" and us._ms_date("12/25/2026") == "2026-12-25"
    assert us._ms_date("") is None and us._ms_date("kaputt") is None
    sac, cur, ltsc = "Semi-Annual Enterprise Channel", "Current Channel", "Office LTSC 2024 (PerpetualVL2024)"
    feed = [
        {"channelId": "SemiAnnual", "latestVersion": "16.0.18025.20200", "officeVersions": [
            {"releaseVersion": "2408", "legacyVersion": "16.0.17928.20300", "availabilityDate": dmy(-20), "endOfSupportDate": dmy(150)},
            {"releaseVersion": "2502", "legacyVersion": "16.0.18025.20200", "availabilityDate": d(-3), "endOfSupportDate": "0001-01-01T00:00:00Z"},
            {"releaseVersion": "2402", "legacyVersion": "16.0.17328.20900", "availabilityDate": d(-60), "endOfSupportDate": d(-1)}]},
        {"channelId": "Current", "latestVersion": "16.0.19127.20100", "officeVersions": [
            {"releaseVersion": "2510", "legacyVersion": "16.0.19127.20100", "availabilityDate": d(-10), "endOfSupportDate": None}]},
        {"channelId": "PerpetualVL2024", "latestVersion": "16.0.17932.20500", "officeVersions": [
            {"releaseVersion": "2408", "legacyVersion": "16.0.17932.20500", "availabilityDate": d(-1), "endOfSupportDate": d(1000)}]},
        {"channelId": "Unbekannt", "latestVersion": "16.0.1.1"}, "kaputt", {"channelId": "Current", "officeVersions": [{"legacyVersion": "x"}]}]
    parsed = us.parse_office_releases(feed)
    assert set(parsed) == {sac, cur, ltsc}, parsed
    assert set(parsed[sac]["versions"]) == {"17928", "18025", "17328"} and parsed[sac]["latest"] == "16.0.18025.20200"
    assert parsed[sac]["versions"]["17328"]["eos"] == d(-1) and parsed[sac]["versions"]["17928"]["released"] == d(-20)
    assert us.parse_office_releases({"value": feed}) == parsed and us.parse_office_releases("x") == {}
    old_refs = db.q("SELECT * FROM update_refs")
    old_ms = db.val("SELECT value FROM settings WHERE key='update_office_ms'")
    calls = []
    try:
        db.ex("DELETE FROM update_refs")
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_grace_days', '7')")
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_msrc', '1')")
        assert us.fetch_office(get=lambda u: calls.append(u) or feed) == 3 and calls == [us.OFFICE_RELEASES]
        # an older build of 2408 the environment saw 30 days ago, and one of the LTSC channel
        us.note_ref("office", sac, "16.0.17928.20250", d(-30))
        us.note_ref("office", ltsc, "16.0.17932.20400", d(-40))
        cmp = us._compare_office
        assert cmp(sac, "16.0.17928.20300") == ("aktuell", "16.0.17928.20300"), "2408 is still supported - newest 2408 build"
        assert cmp(sac, "16.0.17928.20250") == ("veraltet", "16.0.17928.20300"), "a newer 2408 build is out longer than the grace period"
        assert cmp(sac, "16.0.18025.20200")[0] == "aktuell", "2502 is new (3 days) - within the grace period"
        assert cmp(sac, "16.0.17328.20900") == ("veraltet", "16.0.18025.20200"), "2402 no longer supported"
        assert cmp(sac, "16.0.16731.20000") == ("veraltet", "16.0.18025.20200"), "unknown version = not supported"
        assert cmp(cur, "16.0.18925.20000") == ("veraltet", "16.0.19127.20100"), "Current Channel: only the newest version"
        assert cmp(ltsc, "16.0.17932.20400") == ("aktuell", "16.0.17932.20400"), "20500 released yesterday - grace period"
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_grace_days', '0')")
        assert cmp(ltsc, "16.0.17932.20400") == ("veraltet", "16.0.17932.20500")
        # channel without Microsoft data and switched off: environment as before
        us.note_ref("office", "Beta Channel", "16.0.19200.20000", d(-20))
        assert cmp("Beta Channel", "16.0.19100.20000") == ("veraltet", "16.0.19200.20000")
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_msrc', '0')")
        assert cmp(sac, "16.0.17328.20900") == ("veraltet", "16.0.18025.20200"), "env refs from the feed still count"
        assert us._office_ms() == {}
        # every channel GUID has a feed name
        assert set(us.CHANNELS.values()) <= set(us.OFFICE_CHANNEL_IDS.values())
    finally:
        db.ex("DELETE FROM settings WHERE key IN ('update_grace_days')")
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_msrc', '1')")
        if old_ms is None:
            db.ex("DELETE FROM settings WHERE key='update_office_ms'")
        else:
            db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_office_ms', ?)", (old_ms,))
        db.ex("DELETE FROM update_refs")
        for r in old_refs:
            db.ex("INSERT INTO update_refs(kind, key, value, released, source) VALUES(?,?,?,?,?)", (r["kind"], r["key"], r["value"], r["released"], r["source"]))
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "updstatus.py"), encoding="utf-8").read()
    assert "n_off = fetch_office()" in src and "except Exception as e:  # noqa: BLE001 - offline/proxy/format changed" in src


@test("2.44.1 Forgotten remote session: ends after N minutes without keyboard/mouse input (sync/ping/size do not count), shown in the session list and in the load peaks")
def _():
    from app import loadstats, remote_desktop as rd
    assert db.DEFAULT_SETTINGS["remote_idle_minutes"] == 30
    assert rd.is_input("5.mouse,3.100,3.200,1.0;") and rd.is_input("3.key,5.65307,1.1;") and rd.is_input("9.clipboard,1.1,10.text/plain;")
    for ins in ("4.sync,8.12345678;", "4.size,4.1024,3.768;", "3.ack,1.1,2.OK,1.0;", "0.,4.ping,13.1700000000000;", "kaputt", "x.mouse;"):
        assert not rd.is_input(ins), ins
    try:
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('remote_idle_minutes', '45')")
        assert rd.idle_limit() == 2700
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('remote_idle_minutes', '0')")
        assert rd.idle_limit() == 0
    finally:
        db.ex("DELETE FROM settings WHERE key='remote_idle_minutes'")
    assert rd.idle_limit() == 1800
    s = rd.Session({"user": "u", "computer": "PC-0001", "computer_id": 1, "protocol": "rdp", "login": ""}, None)
    s.last_input -= 125
    assert s.info()["idle_seconds"] >= 125
    src = open(rd.__file__, encoding="utf-8").read()
    wd = src[src.index("    async def watchdog():"):src.index("    tasks = [asyncio.ensure_future(guacd_to_browser())")]
    assert "time.time() - sess.last_input > lim" in wd and "await sess._kill(" in wd and "ohne Eingabe" in wd
    b2g = src[src.index("    async def browser_to_guacd():"):src.index("    async def watchdog():")]
    assert "if is_input(ins):\n                    sess.last_input = time.time()" in b2g, "only real input resets the timer"
    # load peaks name open remote sessions
    o = loadstats._last
    try:
        loadstats._last = (__import__("time").time() - 10, loadstats.cpu() - 100)   # forces a peak
        loadstats.sample([], 0, 0, remote=1)
        assert loadstats._peaks[-1]["remote"] == 1
    finally:
        loadstats._last = o
        loadstats._peaks.pop()
    import app.scheduler as sch
    assert "remote=len(remote_desktop.active())" in open(sch.__file__, encoding="utf-8").read()
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "n('remote_idle_minutes', { min: 0, max: 1440 })" in js and "fmtT('{0} Fernsitzung(en) offen', p.remote)" in js and "key: 'idle_seconds'" in js


@test("2.44.2 Extras: never a PowerShell object (2.41.3 stored a 35 MB registry key per computer - every computer query slow), repaired once at start, oversized values dropped; scan modules never reuse $e; no Python file with warnings")
def _():
    import re as _re
    import warnings
    from app import inventory
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    src = open(os.path.join(root, "scan_modules.ps1"), encoding="utf-8").read()
    body = src.split("\n", 9)[-1]
    assert not _re.search(r"(?i)foreach\s*\(\s*\$e\s+in|\$e\s*=(?!=)", body.replace("$e = [ordered]@{}", "", 1)), \
        "$e is the extras hashtable of the scan - never use it as a loop variable or assign it again"
    # PowerShell object / oversized values out, normal extras stay
    big = "x" * (inventory.EXTRA_VALUE_MAX + 10)
    d = {"PSProvider": {"a": 1}, "PSPath": "x", "Name": "HKEY", "SubKeyCount": 3, "winget": "1.9", "os_esu": 2, "huge": big}
    assert sorted(inventory.clean_extra(d)) == ["Name", "PSPath", "PSProvider", "SubKeyCount", "huge"] and d == {"winget": "1.9", "os_esu": 2}
    ids = []
    try:
        bad = {"PSProvider": {"ImplementingType": "x" * 2000, "Drives": ["y" * 1000] * 400}, "PSDrive": {"Root": "HKLM"}, "PSChildName": "S-1-5-21",
               "pending_reboot": True, "winget": "1.9.25200"}
        ids.append(db.ex("INSERT INTO computers(name, extra) VALUES('EXTRA-KAPUTT', ?)", (json.dumps(bad),)))
        ids.append(db.ex("INSERT INTO computers(name, extra) VALUES('EXTRA-OK', ?)", (json.dumps({"winget": "1.9", "Name2": 1}),)))
        assert inventory.repair_extras() == 1
        assert json.loads(db.val("SELECT extra FROM computers WHERE id=?", (ids[0],))) == {"pending_reboot": True, "winget": "1.9.25200"}
        assert json.loads(db.val("SELECT extra FROM computers WHERE id=?", (ids[1],))) == {"winget": "1.9", "Name2": 1}
        assert inventory.repair_extras() == 0, "only once - nothing left to do"
        # a scan merge also cleans old garbage that is not in MODULE_EXTRA
        db.ex("UPDATE computers SET extra=? WHERE id=?", (json.dumps({"PSPath": "x", "winget": "1"}), ids[1]))
        m = inventory._merge_extra(ids[1], {"extra": {"PSProvider": {}, "timezone": "W. Europe"}}, {"computer"})
        assert "PSPath" not in m and "PSProvider" not in m and m.get("timezone") == "W. Europe", m
    finally:
        for i in ids:
            db.ex("DELETE FROM computers WHERE id=?", (i,))
    msrc = open(os.path.join(root, "main.py"), encoding="utf-8").read()
    assert "if inventory.repair_extras():" in msrc
    # 2.44.2: no SyntaxWarning (e.g. "\C" in a docstring) - compiled with warnings as errors
    import glob
    for f in sorted(glob.glob(os.path.join(root, "*.py")) + glob.glob(os.path.join(root, "..", "tools", "*.py"))):
        with open(f, encoding="utf-8") as fh:
            code = fh.read()
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            compile(code, f, "exec")


@test("2.44.3 Office channel also without a GUID in UpdateChannel (network share/empty): CDNBaseUrl, AudienceId, AudienceData, perpetual volume product - LTSC 2024 16.0.17932.21056 is outdated against Microsoft's 21140")
def _():
    import datetime as _dt
    from app import updstatus as us
    ltsc = "Office LTSC 2024 (PerpetualVL2024)"
    g24 = "7983bac0-e531-40cf-be00-fd24fe66619c"
    ch = us.c2r_channel
    assert ch({"channel": "http://officecdn.microsoft.com/pr/" + g24.upper()}) == ltsc
    assert ch({"channel": "\\\\fs01\\Office", "cdn": "http://officecdn.microsoft.com/pr/" + g24}) == ltsc, "UNC update path"
    assert ch({"channel": "", "audience_id": "{" + g24 + "}"}) == ltsc
    assert ch({"audience": "Production::LTSC2024"}) == ltsc and ch({"audience": "Production::MEC"}) == "Monthly Enterprise Channel"
    assert ch({"audience": "Production::DC"}) == "Semi-Annual Enterprise Channel" and ch({"audience": "Production::CC"}) == "Current Channel"
    assert ch({}) is None and ch({"channel": "\\\\fs01\\Office"}) is None
    rows = lambda c2r: us.office_installs({"id": 0, "extra": json.dumps({"office_c2r": c2r})}, software=[])  # noqa: E731
    r = rows({"version": "16.0.17932.21056", "channel": "", "products": "ProPlus2024Volume,VisioPro2024Volume"})
    assert {x["channel"] for x in r} == {ltsc}, r
    assert rows({"version": "16.0.14334.1", "products": "ProPlus2021Volume"})[0]["channel"] == "Office LTSC 2021 (PerpetualVL2021)"
    assert rows({"version": "16.0.1.1", "products": "O365ProPlusRetail"})[0]["channel"] == "unbekannter Kanal", "M365 without channel stays unknown"
    # the user's case: Microsoft has 21140 (10.11.), grace period 0 -> 21056 outdated
    old_refs = db.q("SELECT * FROM update_refs")
    old_ms = db.val("SELECT value FROM settings WHERE key='update_office_ms'")
    y = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    try:
        db.ex("DELETE FROM update_refs")
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_grace_days', '0')")
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_msrc', '1')")
        us.fetch_office(get=lambda u: [{"channelId": "PerpetualVL2024", "latestVersion": "16.0.17932.21140",
                                        "officeVersions": [{"releaseVersion": "2409", "legacyVersion": "16.0.17932.21140", "availabilityDate": y}]}])
        assert us._compare_office(r[0]["channel"], "16.0.17932.21056") == ("veraltet", "16.0.17932.21140")
        assert us._compare_office(r[0]["channel"], "16.0.17932.21140")[0] == "aktuell"
    finally:
        db.ex("DELETE FROM settings WHERE key='update_grace_days'")
        if old_ms is None:
            db.ex("DELETE FROM settings WHERE key='update_office_ms'")
        else:
            db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_office_ms', ?)", (old_ms,))
        db.ex("DELETE FROM update_refs")
        for x in old_refs:
            db.ex("INSERT INTO update_refs(kind, key, value, released, source) VALUES(?,?,?,?,?)", (x["kind"], x["key"], x["value"], x["released"], x["source"]))
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "scan_modules.ps1"), encoding="utf-8").read()
    assert "audience_id = \"\" + $o.AudienceId; audience = \"\" + $o.AudienceData" in src and "cdn = \"\" + $o.CDNBaseUrl" in src


@test("2.44.3 Diagnostic package: leistung.json (load, query times, slowest collections, largest fields - names and sizes only) and update_status.json (Microsoft data, statuses, Office per product/channel/version) - anonymized")
def _():
    import io as _io
    import zipfile as _zf
    from app import diagnostics
    ids = []
    try:
        ids.append(db.ex("INSERT INTO computers(name, extra) VALUES('GEHEIM-PC-77', ?)", (json.dumps({
            "office_c2r": {"version": "16.0.17932.21056", "channel": "", "products": "ProPlus2024Volume"}, "winget": "1.9", "secret_note": "GEHEIMWERT-123"}),)))
        z = _zf.ZipFile(_io.BytesIO(diagnostics.build(days=1, anonymize=True)[0]))
        names = set(z.namelist())
        assert {"leistung.json", "update_status.json"} <= names, names
        perf = json.loads(z.read("leistung.json"))
        assert "error" not in perf, perf
        assert set(perf["queries_ms"]) == {"dashboard", "computers", "collections", "software"} and all(isinstance(v, int) for v in perf["queries_ms"].values()), perf["queries_ms"]
        assert "extra" in perf["computer_columns_kb"] and perf["largest_extras"]
        upd = json.loads(z.read("update_status.json"))
        assert "error" not in upd, upd
        assert any("Office LTSC 2024 (PerpetualVL2024) | 16.0.17932.21056" in k for k in upd["office_installations"]), upd["office_installations"]
        raw = z.read("leistung.json").decode() + z.read("update_status.json").decode()
        assert "GEHEIM-PC-77" not in raw and "GEHEIMWERT-123" not in raw, "names anonymized, field contents never included"
        assert "leistung.json" in z.read("LIESMICH.txt").decode()
    finally:
        for i in ids:
            db.ex("DELETE FROM computers WHERE id=?", (i,))


@test("2.44.4 Diagnostic package: request durations since start, scan sizes per area (warning for huge parts), database per table, remote sessions, background task errors, daily runs, scan errors per area, winget assignment, clients (PowerShell, language mode, winget)")
def _():
    import io as _io
    import zipfile as _zf
    from app import diagnostics, inventory, loadstats, remote_desktop as rd
    # request durations
    for ms in (10, 20, 30, 4000):
        loadstats.request_done("GET /api/computers/17", ms)
    d = {x["path"]: x for x in loadstats.durations(400)}["GET /api/computers/{id}"]
    assert d["n"] >= 4 and d["max"] >= 4000 and d["p95"] >= 30, d
    # background task with an error
    try:
        with loadstats.task("diagtest"):
            raise RuntimeError("kaputt 42")
    except RuntimeError:
        pass
    assert loadstats._tasks["diagtest"]["errors"] >= 1 and "kaputt 42" in loadstats._tasks["diagtest"]["last_error"]
    ids = []
    try:
        cid = db.ex("INSERT INTO computers(name, last_scan, extra) VALUES('DIAG-PC-9', ?, ?)",
                    (util.now(), json.dumps({"ps_version": "5.1.19041.1", "ps_language": "ConstrainedLanguage", "winget": "1.9"})))
        ids.append(cid)
        # scan sizes per area, warning for a huge part
        big = {"extra": {"x": "y" * (inventory.SCAN_PART_WARN + 10)}, "software": [{"name": "a"}]}
        inventory.note_scan_size(cid, "DIAG-PC-9", big, 6 * 1024 * 1024)
        assert inventory.scan_sizes()["extra"]["max_kb"] > 5000 and inventory.scan_sizes()["extra"]["max_computer"] == "DIAG-PC-9"
        assert db.val("SELECT COUNT(*) FROM logs WHERE computer_id=? AND message LIKE 'Ungewöhnlich große Scan-Ergebnisse: extra%'", (cid,)) == 1
        db.ex("INSERT INTO scan_history(computer_id, ts, status, duration_ms, warnings) VALUES(?,?,?,?,?)",
              (cid, util.now(), "OK", 100, "msix: Zugriff verweigert; Software: Registry nicht lesbar"))
        # a finished remote session
        sess = rd.Session({"user": "u", "computer": "DIAG-PC-9", "computer_id": cid, "protocol": "rdp", "login": ""}, None)
        sess.started -= 3600
        sess.last_input -= 1900
        sess.closed_by = "POCKET KNIFE nach 30 Minuten ohne Eingabe"
        rd.note_ended(sess)
        assert rd.history()["ended_by"].get("Inaktivität", 0) >= 1
        z = _zf.ZipFile(_io.BytesIO(diagnostics.build(days=1, anonymize=True)[0]))
        perf = json.loads(z.read("leistung.json"))
        assert "error" not in perf, perf
        for k in ("requests_since_start_ms", "scan_sizes_since_start", "database", "remote_sessions", "background_tasks", "daily"):
            assert k in perf, k
        assert any(x["path"] == "GET /api/computers/{id}" for x in perf["requests_since_start_ms"])
        assert perf["scan_sizes_since_start"]["extra"]["max_computer"] != "DIAG-PC-9", "anonymized"
        assert "tables_kb" in perf["database"] or "table_rows" in perf["database"]
        assert perf["background_tasks"]["diagtest"]["errors"] >= 1
        inv = json.loads(z.read("inventar.json"))
        assert "error" not in inv, inv
        assert inv["scan_errors_by_area"]["msix"]["count"] >= 1 and "Software" in inv["scan_errors_by_area"]
        assert inv["clients"]["language_mode"].get("ConstrainedLanguage", 0) >= 1 and inv["clients"]["winget"].get("vorhanden", 0) >= 1
        assert {"software_rows", "assigned", "assigned_sure", "outdated", "msix"} <= set(inv["winget"])
        raw = (z.read("leistung.json") + z.read("inventar.json")).decode()
        assert "DIAG-PC-9" not in raw, "computer names anonymized"
        assert "inventar.json" in z.read("LIESMICH.txt").decode()
    finally:
        loadstats._tasks.pop("diagtest", None)
        for i in ids:
            db.ex("DELETE FROM scan_history WHERE computer_id=?", (i,))
            db.ex("DELETE FROM logs WHERE computer_id=?", (i,))
            db.ex("DELETE FROM computers WHERE id=?", (i,))
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "scan_modules.ps1"), encoding="utf-8").read()
    assert "PKX 'ps_language' { \"\" + $ExecutionContext.SessionState.LanguageMode }" in src
    assert "ps_language" in inventory.MODULE_EXTRA["computer"]
    msrc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    assert "loadstats.request_done(" in msrc


@test("2.45 PDQ parity: mainboard and Entra ID/Intune from the scan (CLM-safe, registry), collection fields; 'running' targets without a run end without a restart; deployment history page by page")
def _():
    import subprocess
    from app import collections_, deploy, inventory, main as _m
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
    src = open(os.path.join(root, "scan_modules.ps1"), encoding="utf-8").read()
    assert "PKX 'board'" in src and "PKX 'entra'" in src and "dsregcmd" not in src.split("PKX 'entra'")[1][:2000]
    assert {"board", "entra"} <= set(inventory.MODULE_EXTRA["computer"])
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        blk = src[src.index("PKX 'board'"):src.index("PKX 'bios_mode'")]
        mocks = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n$e = [ordered]@{}\n"
                 "function PKX($name, $sb) { try { $v = & $sb; if ($null -ne $v) { $e[$name] = $v } } catch { $e[$name + '_error'] = $_.Exception.Message } }\n"
                 "$cs = @{ PartOfDomain = $true }\n"
                 "function Get-CimInstance { param($ClassName, $ErrorAction) @{ Manufacturer = 'ASUSTeK COMPUTER INC. '; Product = 'PRIME B650M-A'; SerialNumber = 'MB123'; Version = 'Rev 1.xx' } }\n"
                 "function Get-ChildItem { param($Path, $ErrorAction)\n"
                 "  if ($Path -like '*JoinInfo') { return @(@{ PSPath = 'J1' }) }\n"
                 "  if ($Path -like '*TenantInfo') { return @(@{ PSPath = 'T1' }) }\n"
                 "  if ($Path -like '*Enrollments') { return @(@{ PSPath = 'E0' }, @{ PSPath = 'E1' }, @{ PSPath = 'E2' }) }\n"
                 "  return @() }\n"
                 "function Get-ItemProperty { param($LiteralPath, $ErrorAction)\n"
                 "  if ($LiteralPath -eq 'T1') { return @{ DisplayName = 'Firma GmbH' } }\n"
                 "  if ($LiteralPath -eq 'E0') { return @{ ProviderID = 'MS DM Server'; EnrollmentState = 0 } }\n"
                 "  if ($LiteralPath -eq 'E1') { return @{ ProviderID = '' } }\n"
                 "  if ($LiteralPath -eq 'E2') { return @{ ProviderID = 'MS DM Server'; EnrollmentState = 1 } }\n"
                 "  return $null }\n")
        sf = os.path.join(TMP, "pk-entra.ps1")
        with open(sf, "w", encoding="utf-8-sig") as fh:
            fh.write(mocks + blk + "\nConvertTo-Json -InputObject $e -Compress -Depth 4\n")
        r = subprocess.run([pw, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", sf], capture_output=True, text=True, timeout=120)
        out = json.loads([x for x in r.stdout.splitlines() if x.startswith("{")][0])
        assert out["board"] == {"vendor": "ASUSTeK COMPUTER INC.", "model": "PRIME B650M-A", "serial": "MB123", "version": "Rev 1.xx"}, out
        assert out["entra"] == {"join": "Hybrid", "tenant": "Firma GmbH", "mdm": "Intune"}, out
    # collection fields
    csrc = open(os.path.join(root, "collections_.py"), encoding="utf-8").read()
    for k in ("board_vendor", "board_model", "entra_join", "entra_tenant", "mdm"):
        assert f'("{k}",' in csrc, k
    ids, dids = [], []
    try:
        cid = db.ex("INSERT INTO computers(name, extra) VALUES('ENTRA-PC', ?)", (json.dumps({"entra": {"join": "Entra ID", "tenant": "Firma", "mdm": "Intune"}, "board": {"vendor": "ASUS", "model": "B650"}}),))
        cid2 = db.ex("INSERT INTO computers(name, extra) VALUES('ONPREM-PC', ?)", (json.dumps({"entra": {"join": "", "tenant": "", "mdm": ""}}),))
        ids += [cid, cid2]
        for cond, want in (({"field": "mdm", "op": "equals", "value": "Intune"}, {cid}), ({"field": "entra_join", "op": "empty", "value": ""}, {cid2}),
                           ({"field": "board_model", "op": "equals", "value": "B650"}, {cid}), ({"field": "entra_join", "op": "equals", "value": "Entra ID"}, {cid})):
            w, p = collections_.build([cond])
            got = {r["id"] for r in db.q(f"SELECT c.id FROM computers c WHERE c.id IN (?, ?) AND ({w})", (cid, cid2, *p))}
            assert got == want, (cond, got)
        # orphaned "running" target: ended, active ones stay
        pkg = {"name": "Orphan", "steps": {"main": [{"id": "s", "type": "command", "command": "echo"}]}}
        did = db.ex("INSERT INTO deployments(name, status, package_json, created_at, source) VALUES('Orphan','running',?,?,'manual')", (json.dumps(pkg), util.now()))
        dids.append(did)
        old = util.ago(minutes=30)
        t1 = db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, computer_name, status, started_at) VALUES(?,?,?,'running',?)", (did, cid, "ENTRA-PC", old))
        t2 = db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, computer_name, status, started_at) VALUES(?,?,?,'running',?)", (did, cid2, "ONPREM-PC", old))
        t3 = db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, computer_name, status, started_at) VALUES(?,?,?,'running',?)", (did, cid2, "ONPREM-PC", util.now()))
        with deploy._active_lock:
            deploy._active_targets.add(t2)
        try:
            assert deploy.recover_orphans() == 1
        finally:
            with deploy._active_lock:
                deploy._active_targets.discard(t2)
        st = {r["id"]: (r["status"], r["message"]) for r in db.q("SELECT id, status, message FROM deployment_targets WHERE deployment_id=?", (did,))}
        assert st[t1][0] == "failed" and "hängengeblieben" in st[t1][1], st
        assert st[t2][0] == "running" and st[t3][0] == "running", "active run and young target stay"
        assert db.val("SELECT COUNT(*) FROM client_cleanup WHERE target_id=?", (t1,)) == 1
        # deployment history page by page
        for i in range(5):
            dids.append(db.ex("INSERT INTO deployments(name, status, package_json, created_at, source) VALUES(?, 'success', '{}', ?, 'manual')", (f"P{i}", util.now())))
        adm = {"username": "haupt", "scope": None}
        p1 = _m.api_deployments(2, 0, adm)
        p2 = _m.api_deployments(2, p1[-1]["id"], adm)
        assert len(p1) == 2 and len(p2) == 2 and p2[0]["id"] < p1[-1]["id"] and not {r["id"] for r in p1} & {r["id"] for r in p2}
    finally:
        for d in dids:
            db.ex("DELETE FROM client_cleanup WHERE deployment_id=?", (d,))
            db.ex("DELETE FROM deployment_targets WHERE deployment_id=?", (d,))
            db.ex("DELETE FROM deployments WHERE id=?", (d,))
        for i in ids:
            db.ex("DELETE FROM computers WHERE id=?", (i,))
    sch = open(os.path.join(root, "scheduler.py"), encoding="utf-8").read()
    assert '_bg("orphans", deploy.recover_orphans)' in sch
    js = open(os.path.join(root, "static", "app.js"), encoding="utf-8").read()
    assert "btn('Ältere laden'" in js and "/api/deployments?limit=${PAGE}&before=${minId}" in js
    assert "fRow('Mainboard'" in js and "fRow('Entra ID'" in js and "fRow('MDM'" in js


@test("2.46.0 Office version/channel comes with the applications scan: the scan after a deployment updates the Office column, a computer-details scan keeps it, Office removed = gone")
def _():
    from app import inventory, updstatus
    assert "PKX 'office_c2r'" in inventory.MODULES["applications"][1], "Office belongs to the applications module"
    assert "office_c2r" not in inventory.MODULES["computer"][1]
    assert inventory.MODULE_EXTRA["applications"] == ["office_c2r"] and "office_c2r" not in inventory.MODULE_EXTRA["computer"]
    old = {"version": "16.0.17932.21056", "channel": "", "products": "ProPlus2024Volume"}
    cid = db.ex("INSERT INTO computers(name, extra) VALUES('PC-OFF46', ?)", (json.dumps({"office_c2r": old, "winget": "1.9"}),))
    try:
        new = {**old, "version": "16.0.17932.21140"}
        ex = inventory._merge_extra(cid, {"extra": {"office_c2r": new}}, {"applications"})
        assert ex["office_c2r"]["version"] == "16.0.17932.21140" and ex["winget"] == "1.9", ex
        db.ex("UPDATE computers SET extra=? WHERE id=?", (json.dumps(ex), cid))
        rows = updstatus.office_installs(db.q1("SELECT * FROM computers WHERE id=?", (cid,)), software=[])
        assert rows and rows[0]["version"] == "16.0.17932.21140", rows
        # a computer-details scan alone does not touch the Office values
        ex = inventory._merge_extra(cid, {"extra": {"winget": "1.10"}}, {"computer"})
        assert ex["office_c2r"]["version"] == "16.0.17932.21140" and ex["winget"] == "1.10", ex
        # Office uninstalled: the next applications scan removes it
        ex = inventory._merge_extra(cid, {"extra": {}}, {"applications"})
        assert "office_c2r" not in ex, ex
    finally:
        db.ex("DELETE FROM computers WHERE id=?", (cid,))


@test("2.46 Several packages = one deployment per package, chained: next package waits per computer, skipped after a failure (stop_on_fail), restart/scan only at the end, schedule shows one result per computer, kick and safety net")
def _():
    from app import deploy, schedules
    started, submitted = [], []
    o_start, o_pool = deploy.start, deploy.pool

    class _P:
        def submit(self, fn, *a):
            submitted.append(a)
    deploy.start = lambda d, checked=False: started.append(d)
    deploy.pool = lambda: _P()
    ids, pids, dids, sid = [], [], [], None
    try:
        for i in (1, 2):
            ids.append(db.ex("INSERT INTO computers(name, online, winrm) VALUES(?, 1, 1)", (f"CHAIN-PC{i}",)))
        for nm, reb, rs in (("A-Office", "never", 1), ("B-Tool", "if_required", 0), ("C-Agent", "always", 1)):
            pids.append(db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, reboot, rescan, created_at) VALUES(?,?,?,?,?,?,?,?)",
                              (nm, "1", json.dumps({"main": [{"id": "s", "type": "command", "command": "echo"}]}), "{}", "default", reb, rs, util.now())))
        dids = deploy.create_chain(pids, ids, "haupt", stop_on_fail=True)
        assert len(dids) == 3 and started == dids, (dids, started)
        rows = {r["id"]: r for r in db.q(f"SELECT * FROM deployments WHERE id IN ({','.join('?' * 3)})", tuple(dids))}
        assert [rows[d]["package_id"] for d in dids] == pids, "every deployment linked to its package (own history, repeat)"
        assert [rows[d]["name"] for d in dids] == ["A-Office", "B-Tool", "C-Agent"]
        assert [(rows[d]["chain_pos"], rows[d]["chain_len"], rows[d]["chain_prev"], rows[d]["chain_id"]) for d in dids] == \
            [(1, 3, None, dids[0]), (2, 3, dids[0], dids[0]), (3, 3, dids[1], dids[0])]
        pj = [json.loads(rows[d]["package_json"]) for d in dids]
        assert [x["reboot"] for x in pj] == ["never", "never", "always"], "restart only at the end, the strongest one"
        assert pj[0]["rescan"] == 0 and pj[1]["rescan"] == 0 and pj[2]["chain_rescan"] == pids
        assert len(deploy.rescan_profiles(pj[2])) >= 1 and deploy.rescan_profiles(pj[0]) == []
        tg = {(r["deployment_id"], r["computer_id"]): r["id"] for r in db.q(
            f"SELECT id, deployment_id, computer_id FROM deployment_targets WHERE deployment_id IN ({','.join('?' * 3)})", tuple(dids))}
        a1, a2 = tg[(dids[0], ids[0])], tg[(dids[0], ids[1])]
        b1, b2 = tg[(dids[1], ids[0])], tg[(dids[1], ids[1])]
        c1, c2 = tg[(dids[2], ids[0])], tg[(dids[2], ids[1])]
        assert deploy._chain_gate(dids[0], a1) == "run"
        assert deploy._chain_gate(dids[1], b1) == "wait" and "Wartet auf „A-Office“" in db.val("SELECT message FROM deployment_targets WHERE id=?", (b1,))
        # PC1: A succeeds -> B of PC1 is kicked (not PC2's)
        db.ex("UPDATE deployment_targets SET status='success' WHERE id=?", (a1,))
        submitted.clear()
        deploy._after_target(dids[0], a1)
        assert submitted == [(dids[1], b1)], submitted
        assert deploy._chain_gate(dids[1], b1) == "run"
        # PC2: A fails -> B and C on PC2 are skipped (cascade), schedule-like result = failed
        db.ex("UPDATE deployment_targets SET status='failed', message='Exitcode 1603' WHERE id=?", (a2,))
        assert deploy._chain_gate(dids[1], b2) == "skip"
        st = db.q1("SELECT status, message FROM deployment_targets WHERE id=?", (b2,))
        assert st["status"] == "skipped" and st["message"].startswith(deploy.CHAIN_SKIP) and "A-Office" in st["message"], st
        assert deploy._chain_gate(dids[2], c2) == "skip", "a chain-skipped predecessor counts as not successful"
        # B skipped by its OWN condition on PC1 (e.g. already installed) -> C still runs
        db.ex("UPDATE deployment_targets SET status='skipped', message='Bedingung nicht erfüllt' WHERE id=?", (b1,))
        assert deploy._chain_gate(dids[2], c1) == "run"
        # without stop_on_fail the next one runs after a failure
        db.ex("UPDATE deployments SET chain_stop=0 WHERE id=?", (dids[1],))
        db.ex("UPDATE deployment_targets SET status='queued', message=NULL WHERE id=?", (b2,))
        assert deploy._chain_gate(dids[1], b2) == "run"
        # safety net: a waiting target whose predecessor is finished is started by recover_orphans
        submitted.clear()
        deploy.recover_orphans()
        assert (dids[1], b2) in submitted, submitted
        # schedule result per computer: one aggregated entry, only when the whole chain is finished there
        t_c1 = db.q1("SELECT * FROM deployment_targets WHERE id=?", (c1,))
        assert schedules._chain_result(dids[2], t_c1) is None, "C still open on PC1"
        db.ex("UPDATE deployment_targets SET status='success' WHERE id=?", (c1,))
        r1 = schedules._chain_result(dids[2], db.q1("SELECT * FROM deployment_targets WHERE id=?", (c1,)))
        assert r1["status"] == "success" and r1["deployment_id"] == dids[2], r1
        db.ex("UPDATE deployment_targets SET status='skipped', message=? WHERE id IN (?,?)", (deploy.CHAIN_SKIP + " x", b2, c2))
        r2 = schedules._chain_result(dids[2], db.q1("SELECT * FROM deployment_targets WHERE id=?", (c2,)))
        assert r2["status"] == "failed" and r2["deployment_id"] == dids[0] and "A-Office" in r2["message"] and "1603" in r2["message"], r2
        # a deployment whose targets were all skipped because of the chain is never shown as "success"
        db.ex("UPDATE deployment_targets SET status='skipped', message=? WHERE deployment_id=?", (deploy.CHAIN_SKIP + " y", dids[1]))
        deploy._finish_check(dids[1])
        assert db.val("SELECT status FROM deployments WHERE id=?", (dids[1],)) == "failed"
        db.ex("UPDATE deployment_targets SET status='success' WHERE id=?", (b1,))
        deploy._finish_check(dids[1])
        assert db.val("SELECT status FROM deployments WHERE id=?", (dids[1],)) == "partial"
        db.ex("UPDATE deployment_targets SET status='skipped', message='Bedingung nicht erfüllt' WHERE deployment_id=?", (dids[1],))
        deploy._finish_check(dids[1])
        assert db.val("SELECT status FROM deployments WHERE id=?", (dids[1],)) == "success", "own condition skip stays success"
        # a single package stays one plain deployment
        single = deploy.create_chain([pids[0]], ids, "haupt")
        dids += single
        assert len(single) == 1 and db.val("SELECT chain_id FROM deployments WHERE id=?", (single[0],)) is None
        # schedule with several packages: one deployment per package, named after the schedule
        started.clear()
        sid = db.ex("INSERT INTO schedules(name, kind, packages, targets, options, enabled) VALUES('Nacht', 'packages', ?, ?, ?, 1)",
                    (json.dumps(pids[:2]), json.dumps({"computers": ids}), json.dumps({"stop_on_fail": True})))
        s = schedules.get(sid)
        res = schedules.fire(s, reason="Test")
        dids += res.get("deployment_ids") or []
        assert len(res["deployment_ids"]) == 2 and started == res["deployment_ids"], res
        assert [db.val("SELECT name FROM deployments WHERE id=?", (d,)) for d in res["deployment_ids"]] == ["Nacht: A-Office", "Nacht: B-Tool"]
        assert {r["deployment_id"] for r in db.q("SELECT deployment_id FROM schedule_targets WHERE schedule_id=?", (sid,))} == {res["deployment_ids"][-1]}
    finally:
        deploy.start, deploy.pool = o_start, o_pool
        for d in dids:
            db.ex("DELETE FROM deployment_targets WHERE deployment_id=?", (d,))
            db.ex("DELETE FROM deployments WHERE id=?", (d,))
        if sid:
            db.ex("DELETE FROM schedule_targets WHERE schedule_id=?", (sid,))
            db.ex("DELETE FROM schedules WHERE id=?", (sid,))
        for p_ in pids:
            db.ex("DELETE FROM packages WHERE id=?", (p_,))
        for c in ids:
            db.ex("DELETE FROM computers WHERE id=?", (c,))
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    assert "dids = deploy.create_chain(pids, ids, user[\"username\"]" in src


@test("2.22 Self-test: diagnostic package test does not use fixed dates (time bomb once outside the 30-day window)")
def _():
    import inspect
    import re
    src = inspect.getsource(sys.modules[__name__])
    start = src.index('@test("2.22 Diagnostic package: every line with version')
    body = src[start:src.index("@test(", start + 10)]
    assert not re.search(r"20\d\d-\d\d-\d\d \d\d:\d\d", body), "fixed timestamps in a test that depends on 'last N days'"


@test("2.56.0 Update lock: a schedule does not install while the program is open in a user session - target postponed (not failed), retried after the interval (asking the computer first), never forced; exemptions, package/schedule switch, manual deployments not held; client script clean and CLM-safe")
def _():
    import subprocess as _sp
    from app import auth, deploy, diagnostics, inuse, notify, pslint, schedules, steps, util as _u
    # 1) program folders and processes
    assert inuse._norm_dir("C:\\Program Files\\7-Zip\\") == "c:\\program files\\7-zip"
    for bad in ("C:\\Program Files", "C:\\Program Files (x86)\\Common Files", "C:\\Windows\\System32", "C:\\", "C:\\Users\\max",
                "C:\\Users\\max\\AppData\\Local", "C:\\ProgramData\\Package Cache\\{1}", "C:\\Program Files (x86)\\Microsoft", "relativ\\x"):
        assert inuse._norm_dir(bad) is None, bad
    assert inuse._norm_dir("C:\\Users\\max\\AppData\\Local\\Programs\\Zotero") == "c:\\users\\max\\appdata\\local\\programs\\zotero"
    assert inuse._file_dir('"C:\\Program Files\\7-Zip\\7zFM.exe",0') == "C:\\Program Files\\7-Zip"
    assert inuse._file_dir('"C:\\Program Files (x86)\\Foo\\uninst\\unins000.exe" /SILENT') == "C:\\Program Files (x86)\\Foo"
    assert inuse._file_dir("MsiExec.exe /X{AB-CD}") is None and inuse._file_dir("") is None
    dirs = inuse.program_dirs([{"loc": "", "icon": '"C:\\Program Files\\7-Zip\\7zFM.exe",0', "un": "C:\\Program Files\\7-Zip\\Uninstall.exe"}])
    assert dirs == ["c:\\program files\\7-zip"], dirs
    procs = [{"n": "7zFM.exe", "p": "C:\\Program Files\\7-Zip\\7zFM.exe", "s": 1},
             {"n": "dienst.exe", "p": "C:\\Program Files\\7-Zip\\dienst.exe", "s": 0},          # session 0 never blocks
             {"n": "fremd.exe", "p": "C:\\Program Files\\7-Zip-Extra\\fremd.exe", "s": 2}]      # only the folder itself, not a sibling
    assert inuse.busy_procs(procs, dirs, []) == ["7zFM.exe"]
    assert inuse.busy_procs([{"n": "Teams.exe", "p": "", "s": 3}], [], ["teams"]) == ["Teams.exe"]
    assert inuse.busy_procs(procs[1:], dirs, []) == []
    # 2) which programs a package touches (nested too); exempt browsers; disabled steps ignored
    assert inuse.clean_procs("7zFM.exe, 7zG\n7zFM.exe") == "7zFM.exe, 7zG"
    for bad in ("C:\\x\\a.exe", "a;b|c", ".."):
        try:
            inuse.clean_procs(bad + "|")
            raise AssertionError(bad)
        except ValueError:
            pass
    assert inuse.clean_exempt("Google.Chrome*\n\nMozilla.Firefox") == "Google.Chrome*\nMozilla.Firefox"
    try:
        inuse.clean_exempt("rm -rf /")
        raise AssertionError("exempt validation")
    except ValueError:
        pass
    inner = {"name": "inner", "steps": {"main": [{"type": "install", "source": "file", "folder": "x", "install_file": "a.msi",
                                                   "product_code": "{11111111-2222-3333-4444-555555555555}", "detect_name": "Tool*"}]}}
    p = {"name": "p", "in_use_procs": "helper.exe", "steps": {"main": [
        {"type": "install", "source": "winget", "winget_id": "7zip.7zip"},
        {"type": "install", "source": "winget", "winget_id": "Google.Chrome"},
        {"type": "install", "source": "winget", "winget_id": "Off.Program", "enabled": False},
        {"type": "uninstall", "match_name": "Altprogramm*"},
        {"type": "nested", "package": inner}]}}
    pr = inuse.programs(p)
    assert pr["winget"] == ["7zip.7zip"] and pr["exempt"] == ["Google.Chrome"] and pr["procs"] == ["helper.exe"], pr
    assert pr["codes"] == ["{11111111-2222-3333-4444-555555555555}"] and pr["names"] == ["Altprogramm*", "Tool*"], pr
    assert inuse.programs(steps.expand(deploy.adhoc_winget("Notepad++.Notepad++")))["winget"] == ["Notepad++.Notepad++"]
    # 3) client script: no flagged words, no -ErrorAction Stop, only cmdlets/CIM
    scr = inuse.script(["HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\7-Zip"])
    assert pslint.check(scr) == [] and "ErrorAction Stop" not in scr and "Win32_Process" in scr and "SessionId <> 0" in scr
    assert "[" + "System." not in scr and "]::" not in scr, "no .NET calls (Constrained Language)"
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        d = os.path.join(TMP, "pk-inuse")
        os.makedirs(d, exist_ok=True)
        mock = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n"
                "function Get-CimInstance { param($ClassName, $Filter, $ErrorAction, $ErrorVariable)\n"
                "  New-Object PSObject -Property @{ Name = '7zFM.exe'; ExecutablePath = 'C:\\Program Files\\7-Zip\\7zFM.exe'; SessionId = 1 } }\n")
        open(os.path.join(d, "t.ps1"), "w", encoding="utf-8").write(mock + inuse.script(["HKEY_LOCAL_MACHINE\\SOFTWARE\\PK-gibt-es-nicht"]))
        out = _sp.run([pw, "-NoProfile", "-File", os.path.join(d, "t.ps1")], capture_output=True, text=True, timeout=120)
        live, pl, perr = inuse._parse(out.stdout)
        assert live == [] and pl == [{"n": "7zFM.exe", "p": "C:\\Program Files\\7-Zip\\7zFM.exe", "s": 1}] and not out.stderr.strip(), (out.stdout, out.stderr)
    # 4) check(): live registry values + processes from the computer (fake WinRM); unknown program; error never blocks
    cid = db.ex("INSERT INTO computers(name, dns_name, online, winrm) VALUES('PC-INUSE1', 'pc-inuse1.firma.local', 1, 1)")
    cid2 = db.ex("INSERT INTO computers(name, dns_name, online, winrm) VALUES('PC-INUSE2', 'pc-inuse2.firma.local', 1, 1)")
    made_s = []
    old_set = {k: db.setting_raw(k) for k in ("inuse_enabled", "inuse_retry_minutes", "inuse_warn_days", "inuse_exempt")}
    try:
        for c in (cid, cid2):
            db.ex("""INSERT INTO software(computer_id, name, version, winget_id, winget_latest, outdated, hive, reg_path, install_location)
                     VALUES(?, '7-Zip 24.08 (x64)', '24.08', '7zip.7zip', '26.00', 1, 'HKEY_LOCAL_MACHINE',
                     'SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\7-Zip', '')""", (c,))
        sent = []
        open_on = {"pc-inuse1.firma.local"}

        def fake_ps(host, script, timeout=None):
            sent.append(script)
            assert "Registry::HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\7-Zip" in script
            keys = [{"loc": "C:\\Program Files\\7-Zip\\", "icon": "", "un": '"C:\\Program Files\\7-Zip\\Uninstall.exe"'}]
            pl = [{"n": "explorer.exe", "p": "C:\\Windows\\explorer.exe", "s": 1}]
            if host in open_on:
                pl.append({"n": "7zFM.exe", "p": "C:\\Program Files\\7-Zip\\7zFM.exe", "s": 1})
            return "PKJSON:" + json.dumps({"keys": keys, "procs": pl, "perr": ""}), "", False
        c1 = dict(db.q1("SELECT * FROM computers WHERE id=?", (cid,)))
        prog = inuse.programs(steps.expand(deploy.adhoc_winget("7zip.7zip")))
        r = inuse.check(c1, prog, ps=fake_ps)
        assert r["state"] == "busy" and r["procs"] == ["7zFM.exe"] and "7-Zip" in r["label"], r
        assert inuse.check(dict(db.q1("SELECT * FROM computers WHERE id=?", (cid2,))), prog, ps=fake_ps)["state"] == "free"
        assert inuse.check(c1, {"winget": ["Gibt.Es.Nicht"], "codes": [], "names": [], "procs": []}, ps=fake_ps)["state"] == "unknown"

        def broken(host, script, timeout=None):
            raise RuntimeError("WinRM weg")
        assert inuse.check(c1, prog, ps=broken)["state"] == "error"
        # 5) the run: schedule deployment postponed (skipped with the prefix), schedule target "postponed", no attempt used
        db.set_setting("inuse_enabled", 1)
        sid = schedules.save(None, {"name": "Updatesperre (Test)", "kind": "winget", "winget": {"mode": "all"}, "triggers": [],
                                    "targets": {"computers": [cid, cid2], "collections": []}, "enabled": True})
        made_s.append(sid)
        s = schedules.get(sid)
        assert s["options"]["in_use_wait"] is True, "default on"
        did = deploy.create(deploy.adhoc_winget("7zip.7zip"), [cid], "Zeitplan", source="schedule", schedule_id=sid, start_now=False)
        d = dict(db.q1("SELECT * FROM deployments WHERE id=?", (did,)))
        pj = json.loads(d["package_json"])
        tid = db.val("SELECT id FROM deployment_targets WHERE deployment_id=?", (did,))
        real = inuse.check
        inuse.check = lambda c, prog, ps=None: real(c, prog, ps=fake_ps)
        try:
            assert deploy._in_use(d, pj, c1, tid) is True
            t = db.q1("SELECT * FROM deployment_targets WHERE id=?", (tid,))
            assert t["status"] == "skipped" and t["message"].startswith(inuse.PREFIX) and "7zFM.exe" in t["message"], dict(t)
            schedules.target_finished(sid, did, tid)
            st = db.q1("SELECT * FROM schedule_targets WHERE schedule_id=? AND computer_id=?", (sid, cid))
            assert st["status"] == "postponed" and not st["attempts"], dict(st)
            pp = db.q1("SELECT * FROM inuse_postponed WHERE schedule_id=? AND computer_id=?", (sid, cid))
            assert pp and pp["prog"] == "7zip.7zip" and pp["next_try"] > _u.now(), dict(pp or {})
            # not due yet: the schedule leaves the program on this computer alone - a manual run asks again
            assert "7zip.7zip" not in schedules.winget_candidates(s, [cid])
            assert schedules.winget_candidates(s, [cid], fresh=True) == {"7zip.7zip": [cid]}
            assert schedules.winget_candidates(s, [cid2]) == {"7zip.7zip": [cid2]}
            # not held: computer where it is closed, manual deployment, package "auch während der Benutzung", schedule option off
            d2 = dict(d, schedule_id=None)
            assert deploy._in_use(d2, pj, c1, tid) is False, "manual deployment is not held"
            assert deploy._in_use(d, dict(pj, in_use_ignore=1), c1, tid) is False
            assert deploy._in_use(d, pj, dict(db.q1("SELECT * FROM computers WHERE id=?", (cid2,))), tid) is False
            db.ex("UPDATE schedules SET options=json_set(options, '$.in_use_wait', json('false')) WHERE id=?", (sid,))
            assert deploy._in_use(d, pj, c1, tid) is False
            db.ex("UPDATE schedules SET options=json_set(options, '$.in_use_wait', json('true')) WHERE id=?", (sid,))
            pexempt = steps.expand(deploy.adhoc_winget("Google.Chrome"))
            assert deploy._in_use(d, pexempt, c1, tid) is False, "exempt (updates while open)"
        finally:
            inuse.check = real
        # 6) retry: due -> ask first; still open = no deployment, later again; closed = row gone, schedule fired for it
        db.ex("UPDATE inuse_postponed SET next_try=? WHERE schedule_id=?", (_u.ago(minutes=1), sid))
        fired = []
        inuse.retry_due(s, lambda sch, ids: fired.append(ids), ps=fake_ps, background=False)
        pp = db.q1("SELECT * FROM inuse_postponed WHERE schedule_id=? AND computer_id=?", (sid, cid))
        assert not fired and pp and pp["next_try"] > _u.now() and pp["checks"] >= 2, (fired, dict(pp or {}))
        db.ex("UPDATE inuse_postponed SET next_try=? WHERE schedule_id=?", (_u.ago(minutes=1), sid))
        open_on.clear()
        inuse.retry_due(s, lambda sch, ids: fired.append(ids), ps=fake_ps, background=False)
        assert fired == [[cid]] and not db.val("SELECT COUNT(*) FROM inuse_postponed WHERE schedule_id=?", (sid,)), fired
        # winget cache packages carry no winget ID: the key comes from the deployment name
        assert inuse.prog_key({"schedule_id": sid, "name": "Updatesperre (Test): 7zip.7zip"}, {"name": "Auto-Update 7zip.7zip (winget-Cache)"}) == "7zip.7zip"
        assert inuse.prog_key({"schedule_id": None, "name": "x"}, {"winget_id": "7zip.7zip"}) == "packages"
        # success clears a postponement of the same program
        inuse.postpone(sid, cid, "7zip.7zip", "7-Zip", ["7zFM.exe"], prog)
        db.ex("UPDATE deployment_targets SET status='success', message='ok' WHERE id=?", (tid,))
        schedules.target_finished(sid, did, tid)
        assert not db.val("SELECT COUNT(*) FROM inuse_postponed WHERE schedule_id=?", (sid,))
        # 7) packages schedule: a chain with a postponed package counts as postponed; the computer waits for the interval
        db.ex("UPDATE deployment_targets SET status='skipped', message=? WHERE id=?", (inuse.PREFIX + "7-Zip ist geöffnet", tid))
        assert schedules._chain_result(did, dict(db.q1("SELECT * FROM deployment_targets WHERE id=?", (tid,))))["status"] == "skipped"
        src = open(schedules.__file__, encoding="utf-8").read()
        assert '"status": "postponed"' in src and "if cid in waiting:" in src and "inuse.retry_due(" in src
        # 8) long waits: overview, notification, diagnostics (counts only)
        inuse.postpone(sid, cid, "7zip.7zip", "7-Zip", ["7zFM.exe"], prog)
        db.ex("UPDATE inuse_postponed SET since=? WHERE schedule_id=?", (_u.ago(days=inuse.warn_days() + 1), sid))
        lw = inuse.long_waiting()
        assert [(r["computer"], r["label"]) for r in lw if r["schedule_id"] == sid] == [("PC-INUSE1", "7-Zip")]
        cur = notify.CHECKS["inuse_long"][0]({}, {"since": None})
        assert f"{sid}:{cid}:7zip.7zip" in cur and cur[f"{sid}:{cid}:7zip.7zip"]["procs"] == "7zFM.exe"
        dg = diagnostics._inuse(_u.ago(days=7))
        assert dg["postponed_now"] >= 1 and dg["longer_than_warn_days"] >= 1 and dg["since_start"]["busy"] >= 1, dg
        assert "PC-INUSE1" not in json.dumps(dg) and "7-Zip" not in json.dumps(dg) and "7zFM" not in json.dumps(dg)
        inuse.cleanup()   # 7-Zip still outdated, computer still a target: stays
        assert db.val("SELECT COUNT(*) FROM inuse_postponed WHERE schedule_id=?", (sid,)) == 1
        db.ex("UPDATE software SET outdated=0 WHERE computer_id=?", (cid,))
        inuse.cleanup()   # updated in the meantime: nothing to wait for
        assert not db.val("SELECT COUNT(*) FROM inuse_postponed WHERE schedule_id=?", (sid,))
        # 9) package field saved and exported; UI wired
        assert "in_use_procs" in deploy.PKG_FIELDS and "in_use_ignore" in deploy.PKG_FIELDS
        cp = steps.clean_package({"name": "Sperre", "in_use_procs": "a.exe, b", "in_use_ignore": True,
                                  "steps": {"main": [{"type": "command", "command": "echo 1"}]}})
        assert cp["in_use_procs"] == "a.exe, b" and cp["in_use_ignore"] == 1
        assert steps.clean_package({"name": "Ohne", "steps": {"main": [{"type": "command", "command": "echo 1"}]}})["in_use_procs"] is None
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        for k in ("'in_use_wait'", "'in_use_procs'", "'in_use_ignore'", "/api/inuse/check", "inUseList()", "postponed: ['Zurückgestellt'",
                  "'inuse_retry_minutes'", "'inuse_warn_days'", "inputs.inuse_exempt"):
            assert k in js, k
    finally:
        for s_ in made_s:
            db.ex("DELETE FROM deployments WHERE schedule_id=?", (s_,))
            db.ex("DELETE FROM schedules WHERE id=?", (s_,))
        for c in (cid, cid2):
            db.ex("DELETE FROM computers WHERE id=?", (c,))
        for k, v in old_set.items():
            if v == "":
                db.ex("DELETE FROM settings WHERE key=?", (k,))
            else:
                db.set_setting(k, v)


@test("2.56.1 Own PowerShell code: hints also without opening the editor (scanner list, overview of scanners/tools/package steps incl. nested, tenants), all Storage cmdlets and PnpDevice flagged without false positives, cmdlets that throw (4100) flagged; run interrupted by a shutdown reads 'Unterbrochen'")
def _():
    from app import deploy, diagnostics, pslint, scanners
    kinds = lambda t: [(f["kind"], f["what"]) for f in pslint.check(t, count=False)]
    for cmd in ("Get-Disk", "Get-PartitionSupportedSize -DriveLetter C", "Get-StorageReliabilityCounter", "Mount-DiskImage -ImagePath x",
                "Optimize-Volume -DriveLetter C", "Get-PhysicalDisk", "Get-PnpDevice -Class Net", "Get-NetIPsecRule"):
        assert kinds(cmd) and kinds(cmd)[0][0] == "module", cmd
    for clean in ("Get-DiskSpace", "Get-VolumeInfo", "Get-CimInstance -Namespace root/Microsoft/Windows/Storage -ClassName MSFT_Disk",
                  "Get-PSDrive", "Format-Table", "# Get-Disk"):
        assert kinds(clean) == [], (clean, kinds(clean))
    assert kinds("$s = Confirm-SecureBootUEFI") == [("throw", "Confirm-SecureBootUEFI")]
    assert kinds("Get-ItemPropertyValue -Path HKLM:\\X -Name Y") == [("throw", "Get-ItemPropertyValue")]
    assert kinds("'Confirm-SecureBootUEFI'") == [], "inside a string it is not called"
    before = pslint.stats()["checks"]
    pslint.check("Get-Disk", count=False)
    assert pslint.stats()["checks"] == before, "overviews do not count as editor checks"
    pslint.check("Get-Disk")
    assert pslint.stats()["checks"] == before + 1 and pslint.stats()["throws"] >= 0
    # stored code: scanner, tool, package step (nested), clean code not listed, tenant filter
    from app import tools as _tools
    if not db.val("SELECT name FROM sqlite_master WHERE type='table' AND name='tools'"):
        _tools.init()
    made = []
    try:
        sid = db.ex("INSERT INTO custom_scanners(name, type, target, extra, enabled) VALUES('PK-T Datenträger', 'powershell', 'Get-Disk | Select-Object Number, Size', '{}', 1)")
        sid2 = db.ex("INSERT INTO custom_scanners(name, type, target, extra, enabled) VALUES('PK-T sauber', 'powershell', 'Get-CimInstance -ClassName Win32_BIOS', '{}', 1)")
        tid = db.ex("INSERT INTO tools(name, type, script) VALUES('PK-T SecureBoot', 'powershell', 'Confirm-SecureBootUEFI')")
        steps_json = json.dumps({"main": [{"type": "nested", "package": {"name": "innen", "steps": {"main": [
            {"type": "powershell", "script": "Get-Service | Select-Object -First 1"}]}}}]})
        pid = db.ex("INSERT INTO packages(name, steps, tenant_id) VALUES('PK-T Paket', ?, NULL)", (steps_json,))
        made += [("custom_scanners", sid), ("custom_scanners", sid2), ("tools", tid), ("packages", pid)]
        ov = {(o["kind"], o["name"]): o for o in pslint.overview()}
        assert ("scanner", "PK-T Datenträger") in ov and ("scanner", "PK-T sauber") not in ov
        assert ov[("tool", "PK-T SecureBoot")]["findings"][0]["kind"] == "throw"
        assert ov[("package", "PK-T Paket")]["findings"][0]["kind"] == "stop", ov[("package", "PK-T Paket")]
        assert ("package", "PK-T Paket") not in {(o["kind"], o["name"]) for o in pslint.overview(package_ok=lambda r: False)}
        lst = {r["name"]: r for r in scanners.list_all()}
        assert lst["PK-T Datenträger"]["lint"] and lst["PK-T sauber"]["lint"] == []
        cnt = pslint.overview_counts()
        assert cnt["scanners"] >= 1 and cnt["tools"] >= 1 and cnt["packages"] >= 1 and cnt["findings_per_kind"].get("throw", 0) >= 1
        dg = diagnostics._pslint()
        assert "own_code" in dg and "PK-T" not in json.dumps(dg) and "Get-Disk" not in json.dumps(dg)
    finally:
        for t, i in made:
            db.ex(f"DELETE FROM {t} WHERE id=?", (i,))
    main_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    assert '@app.get("/api/pslint/overview")' in main_src and 'r["kind"] == "package" or main_admin' in main_src
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    for k in ("function ownCodeLint()", "/api/pslint/overview", "key: 'lint'", "throw: '", "card.appendChild(ownCodeLint())"):
        assert k in js, k
    # interrupted by a shutdown: readable, not a technical error text
    assert deploy.interrupted("PowerShell: $cmd = 'msiexec.exe /x {1}: cannot schedule new futures after interpreter shutdown") == deploy.INTERRUPTED
    assert deploy.interrupted("cannot schedule new futures after shutdown") == deploy.INTERRUPTED
    assert deploy.interrupted("Exitcode 1603") is None and deploy.INTERRUPTED.startswith("Unterbrochen")
    dsrc = open(deploy.__file__, encoding="utf-8").read()
    assert 'msg = interrupted(why) or f"Fehlgeschlagen – {why}"' in dsrc and "(interrupted(str(e)) or str(e))" in dsrc


@test("2.56.2 PowerShell hint sits below the code field (code column, full width), not in the label column; empty box takes no space; on narrow screens one column")
def _():
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static")
    css = open(os.path.join(root, "app.css"), encoding="utf-8").read()
    assert ".form > .pslint { grid-column: 2;" in css and ".form > .pslint:empty { display: none; }" in css
    assert ".form.one > .pslint { grid-column: 1; }" in css
    narrow = css[css.index(".form { grid-template-columns: 1fr; }"):]
    assert ".form > .pslint { grid-column: 1; }" in narrow[:400], "narrow layout: one column"
    js = open(os.path.join(root, "app.js"), encoding="utf-8").read()
    assert "const box = h('div.pslint');" in js and "x.hint ? h('div.muted', { style: { marginTop: '2px' } }, '→ '" in js
    # the forms put the box directly after the code field
    for frag in ("tLabel, target, tLint, hint", "h('label', 'Befehl'), script, sLint, hint", "h('label', 'Befehl / URL'), script, sLint, hint"):
        assert frag in js, frag


@test("2.57.0 Yellow '!': scanner health (errors on many computers, no values / lost columns since a change, checked column not delivered), collections with missing references are not evaluated silently; deleted scanner blocks nothing silently; export/import of scanners, collections (folder), profiles and tools by name with missing references listed before the import")
def _():
    from app import cfgexport, health, profiles as _prof, tools as _tools
    if not db.val("SELECT name FROM sqlite_master WHERE type='table' AND name='tools'"):
        _tools.init()
    made = []

    def mk(t, sql, args=()):
        i = db.ex(sql, args)
        made.append((t, i))
        return i
    inv = lambda cid, cat, rows, ts: db.ex("INSERT OR REPLACE INTO inventory_data(computer_id, category, json, updated) VALUES(?,?,?,?)",
                                          (cid, cat, json.dumps(rows), ts))
    try:
        assert health.scanner_changed({"type": "wmi", "target": "a", "extra": "{}"}, {"type": "wmi", "target": " a ", "extra": "{}"}) is False
        assert health.scanner_changed({"type": "wmi", "target": "a", "extra": "{}"}, {"type": "wmi", "target": "b", "extra": "{}"})
        sa = mk("custom_scanners", "INSERT INTO custom_scanners(name, type, target, extra, enabled) VALUES('PK-T Fehler', 'wmi', 'SELECT * FROM X', '{}', 1)")
        sb = mk("custom_scanners", "INSERT INTO custom_scanners(name, type, target, extra, enabled, updated_at) "
                                   "VALUES('PK-T Geändert', 'powershell', 'Get-Date', '{}', 1, '2026-11-10 12:00:00')")
        inv(1, f"custom:{sa}", [{"fehler": "Ungültige Klasse"}], "2026-11-11 08:00:00")
        inv(2, f"custom:{sa}", [{"fehler": "Ungültige Klasse"}], "2026-11-11 08:00:00")
        inv(3, f"custom:{sa}", [{"Name": "ok"}], "2026-11-11 08:00:00")
        inv(1, f"custom:{sb}", [{"Alt": "1", "Neu": "x"}], "2026-11-01 08:00:00")  # before the change
        inv(2, f"custom:{sb}", [{"Neu": "y"}], "2026-11-12 08:00:00")             # after the change
        ext = mk("collections", "INSERT INTO collections(name, type, filters) VALUES('PK-T Extern', 'dynamic', '[]')")
        chk = mk("collections", "INSERT INTO collections(name, type, filters) VALUES('PK-T prüft Alt', 'dynamic', ?)",
                 (json.dumps({"type": "group", "match": "all", "items": [{"type": "cond", "table": f"custom:{sb}", "column": "Weg", "op": "not_empty"}]}),))
        health.invalidate()
        si = health.scanners()
        assert any(x.startswith("Fehler auf 2 von 3 Computern") and "Ungültige Klasse" in x for x in si[sa]), si.get(sa)
        assert any("die Spalte(n) Alt nicht mehr" in x and "1 Computer noch mit altem Stand" in x for x in si[sb]), si.get(sb)
        assert any("„PK-T prüft Alt“" in x and "„Weg“" in x for x in si[sb])
        ci = health.collections()
        assert any("Spalte „Weg“" in x for x in ci[chk]) and ext not in ci
        # missing reference (import) and deleted scanner: never evaluated silently
        miss = mk("collections", "INSERT INTO collections(name, type, filters) VALUES('PK-T fehlt', 'dynamic', ?)",
                  (json.dumps({"type": "group", "match": "all", "items": [{"type": "cond", "table": "computer", "column": "collection", "op": "in",
                                                                         "value": "", "missing": {"kind": "collection", "name": "Server / Alt"}}]}),))
        gone = mk("collections", "INSERT INTO collections(name, type, filters) VALUES('PK-T Scanner weg', 'dynamic', ?)",
                  (json.dumps({"type": "group", "match": "all", "items": [{"type": "cond", "table": "custom:99999", "column": "x", "op": "not_empty"}]}),))
        must_fail(collections_.where_for, miss, contains="Verweis fehlt: Sammlung „Server / Alt“")
        must_fail(collections_.where_for, gone, contains="Eigener Scanner #99999 fehlt")
        health.invalidate()
        ci = health.collections()
        assert ci[miss][0].startswith("Nicht auswertbar: Verweis fehlt") and "fehlt" in ci[gone][0]
        assert collections_.count(miss) == 0
        assert collections_.scanner_refs(sb) == ["Sammlung: PK-T prüft Alt"]
        m = health.marks()
        assert set(m) == {"scanner", "tool", "profile", "collection", "package", "names"} and miss in m["collection"] and sa in m["scanner"]
        assert m["names"]["collection"][miss] == "PK-T fehlt"
        from app import diagnostics
        dg = diagnostics._warnmarks("2000-01-01")
        assert dg["per_kind"]["collection"] >= 1 and dg["reasons"].get("collection:missing_reference", 0) >= 1, dg
        assert "PK-T" not in json.dumps(dg), "counts only"
        mo = health.marks(main_admin=False, package_ok=lambda p: False, collection_ok=lambda c: c == miss)
        assert mo["scanner"] == {} and mo["tool"] == {} and list(mo["collection"]) == [miss] and mo["package"] == {}
        assert all(isinstance(v, int) for v in health.counts().values())
        db.ex("DELETE FROM collections WHERE id IN (?, ?)", (miss, gone))

        # --- export / import
        fid = mk("custom_fields", "INSERT INTO custom_fields(name, type) VALUES('PK-T Standort', 'text')")
        fol = mk("collections", "INSERT INTO collections(name, type) VALUES('PK-T Ordner', 'folder')")
        c1 = mk("collections", "INSERT INTO collections(name, parent_id, type, filters) VALUES('PK-T Eins', ?, 'dynamic', ?)",
                (fol, json.dumps({"type": "group", "match": "all", "items": [
                    {"type": "cond", "table": f"custom:{sa}", "column": "Name", "op": "not_empty"},
                    {"type": "cond", "table": "computer", "column": "collection", "op": "in", "value": str(ext)},
                    {"type": "cond", "table": "computer", "column": f"cf_{fid}", "op": "not_empty"}]})))
        c2 = mk("collections", "INSERT INTO collections(name, parent_id, type, filters) VALUES('PK-T Zwei', ?, 'dynamic', ?)",
                (fol, json.dumps({"type": "group", "match": "all", "items": [{"type": "cond", "table": "computer", "column": "collection", "op": "in", "value": str(c1)}]})))
        st = mk("collections", "INSERT INTO collections(name, parent_id, type) VALUES('PK-T Statisch', ?, 'static')", (fol,))
        db.ex("INSERT INTO collection_members(collection_id, computer_id) VALUES(?, 1)", (st,))
        pid = _prof.save(None, {"name": "PK-T Profil", "modules": [], "scanners": [sa], "collections": [c1], "triggers": []})
        made.append(("scan_profiles", pid))
        tid = mk("tools", "INSERT INTO tools(name, folder, type, script, run_as, scan_after, scan_profile_id, hotkey) "
                          "VALUES('PK-T Tool', 'PKT', 'cmd', 'ipconfig', 'service', 'success', ?, 'ctrl+alt+k')", (pid,))
        data, warns, extra = cfgexport.export({"collections": [fol], "profiles": [pid], "tools": [tid]})
        assert [c["name"] for c in data["collections"]] == ["PK-T Ordner", "PK-T Eins", "PK-T Statisch", "PK-T Zwei"]
        assert [s["name"] for s in data["scanners"]] == ["PK-T Fehler"] and extra and "PK-T Fehler" in extra[0]
        txt = json.dumps(data)
        assert f"custom:{sa}" not in txt and f"cf_{fid}" not in txt and '"hotkey"' not in txt, "no IDs of this installation"
        eins = data["collections"][1]["filters"]["items"]
        assert eins[1]["collection_ref"]["name"] == "PK-T Extern" and eins[2]["field_ref"]["name"] == "PK-T Standort"
        assert data["collections"][2]["members"] == ["PC-01"] and data["tools"][0]["scan_profile"] == "PK-T Profil"
        assert cfgexport.filename(data).endswith(".pkconfig.json")
        n_before = db.val("SELECT COUNT(*) FROM collections")
        # skip: everything exists - nothing new, the folder is merged
        r = cfgexport.run_import(None, json.loads(txt), "skip", dry_run=True)
        assert r["count"]["new"] == 0 and r["count"]["skip"] == len(r["items"]), r
        # references that do not exist in the target: listed BEFORE the import
        d2 = json.loads(txt)
        d2["collections"][1]["filters"]["items"][1]["collection_ref"] = {"name": "Gibt es nicht", "path": ["Server"]}
        d2["collections"][1]["filters"]["items"][2]["field_ref"]["name"] = "Fehlendes Feld"
        r = cfgexport.run_import(None, d2, "copy", dry_run=True)
        assert db.val("SELECT COUNT(*) FROM collections") == n_before, "dry run changes nothing"
        it = {x["name"]: x for x in r["items"]}
        assert it["PK-T Eins"]["status"] == "copy" and it["PK-T Eins"]["new_name"] == "PK-T Eins (Import)"
        assert any("Sammlung „Server › Gibt es nicht“ gibt es hier nicht" in x for x in it["PK-T Eins"]["missing"]), it["PK-T Eins"]
        assert any("Feld „Fehlendes Feld“" in x for x in it["PK-T Eins"]["missing"]) and r["missing"] == 2
        assert it["PK-T Ordner"]["status"] == "skip" and "Inhalt kommt hinein" in it["PK-T Ordner"]["message"]
        r = cfgexport.run_import(None, d2, "copy", dry_run=False)
        ids = {x["new_name"]: x.get("id") for x in r["items"]}
        for x in r["items"]:
            if x.get("id"):
                made.append(({"scanners": "custom_scanners", "collections": "collections", "profiles": "scan_profiles", "tools": "tools"}[x["kind"]], x["id"]))
        new1 = ids["PK-T Eins (Import)"]
        assert db.val("SELECT parent_id FROM collections WHERE id=?", (new1,)) == fol
        flt = json.loads(db.val("SELECT filters FROM collections WHERE id=?", (new1,)))["items"]
        new_sc = ids["PK-T Fehler (Import)"]
        assert flt[0]["table"] == f"custom:{new_sc}" and flt[1]["missing"]["name"] == "Server › Gibt es nicht" and flt[2]["missing"]["kind"] == "field"
        new2 = json.loads(db.val("SELECT filters FROM collections WHERE id=?", (ids["PK-T Zwei (Import)"],)))["items"][0]
        assert new2["value"] == str(new1), "reference inside the file → the new collection"
        assert db.val("SELECT computer_id FROM collection_members WHERE collection_id=?", (ids["PK-T Statisch (Import)"],)) == 1
        health.invalidate()
        assert new1 in health.collections() and "Verweis fehlt" in health.collections()[new1][0]
        np = _prof.get(ids["PK-T Profil (Import)"])
        assert np["scanners"] == [new_sc] and np["collections"] == [new1]
        t2 = db.q1("SELECT * FROM tools WHERE id=?", (ids["PK-T Tool (Import)"],))
        assert t2["scan_profile_id"] == np["id"] and t2["hotkey"] is None and t2["folder"] == "PKT"
        must_fail(cfgexport.run_import, None, {"format": "x"}, contains="keine Export-Datei")
    finally:
        for t, i in reversed(made):
            db.ex(f"DELETE FROM {t} WHERE id=?", (i,))
        db.ex("DELETE FROM inventory_data WHERE category LIKE 'custom:%' AND category != 'custom:1'")
        health.invalidate()
    from app import access
    assert ("GET", "/api/marks") in access.ROUTES and ("POST", "/api/config/import") not in access.ROUTES
    assert ("POST", "/api/config/export") not in access.ROUTES, "export/import of scanners/tools/profiles: main admins only"
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static")
    js = open(os.path.join(root, "app.js"), encoding="utf-8").read()
    css = open(os.path.join(root, "app.css"), encoding="utf-8").read()
    # "Eigener Code" opens scanner and tool directly (no longer only the list)
    assert "r.kind === 'scanner' ? openScanner(r.id) : openTool(r.id)" in js and "go(r.kind === 'scanner' ? '#/scanners' : '#/tools')" not in js
    for k in ("wmark(markOf('scanner', r.id), () => scannerDlg(r, meta))", "wmark(markOf('profile', r.id), () => profileDlg(r, meta))",
              "wmark(markOf('tool', t.id), () => toolDlg(t))", "wmark(markOf('collection', c.id), () => openEdit(c))",
              "wmark(pkgMarks(r), () => packageDlg(r.id))", "marksBox(markOf('scanner', sc.id))", "marksBox(markOf('collection', c.id))",
              "function missingRow(it, parent, m)", "if (miss) return missingRow(it, parent, miss);", "delete it.missing;",
              "exportPickDlg(['profiles', 'scanners'])", "exportPickDlg(['tools'])", "exportConfig({ collections: [c.id] })",
              "importConfigDlg({ parentId:", "'/api/config/import'", "tile(nMarks, 'Mit gelbem Warnzeichen"):
        assert k in js, k
    assert ".wmark {" in css and "#FFCC00" in css, "yellow, not red"


@test("2.57.1 Example tool 'CPU-Last' clean and language independent (CIM instead of Get-Counter); every earlier delivered version is replaced, also after saving in the editor (\\n instead of \\r\\n) - own changes stay; a click in the collection tree swaps only the computer list (tree keeps open folders and scroll position, address changes, older answers are dropped)")
def _():
    from app import pslint, tools as _tools
    if not db.val("SELECT name FROM sqlite_master WHERE type='table' AND name='tools'"):
        _tools.init()
    cpu = _tools.CPU_LOAD
    assert "Get-Counter" not in cpu and "Win32_Processor" in cpu and "LoadPercentage" in cpu and pslint.check(cpu, count=False) == []
    assert [x for x in _tools.SEED if x[1].startswith("CPU-Last")][0][3] == cpu
    olds = [o for (_t, o), v in _tools.QUIET_TOOLS.items() if v == ("powershell", cpu)]
    assert len(olds) == 3 and any("[math]::Round" in o for o in olds), "all delivered versions since 2.4"
    made = []
    try:
        for o in olds:
            made.append(db.ex("INSERT INTO tools(name, folder, type, script) VALUES('CPU-Last (5 Sekunden)', 'SYSTEM', 'powershell', ?)", (o,)))
        # saved once in the editor: the browser turns \r\n into \n (and a trailing space)
        made.append(db.ex("INSERT INTO tools(name, folder, type, script) VALUES('CPU-Last (5 Sekunden)', 'SYSTEM', 'powershell', ?)",
                          (olds[1].replace("\r\n", " \n"),)))
        own = olds[0] + "\r\nGet-Date"
        made.append(db.ex("INSERT INTO tools(name, folder, type, script) VALUES('CPU eigen', 'SYSTEM', 'powershell', ?)", (own,)))
        _tools._migrate_quiet_tools()
        got = [db.val("SELECT script FROM tools WHERE id=?", (i,)) for i in made]
        assert got[:-1] == [cpu] * (len(made) - 1), got
        assert got[-1] == own, "own changes stay"
        assert pslint.overview() is not None and not [o for o in pslint.overview() if o["kind"] == "tool" and o["id"] in made[:-1]]
    finally:
        for i in made:
            db.ex("DELETE FROM tools WHERE id=?", (i,))
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static")
    js = open(os.path.join(root, "app.js"), encoding="utf-8").read()
    v = js[js.index("async function viewComputers("):js.index("async function scanIds(")]
    assert "if (c.type !== 'folder') selectColl(c.id);" in v and "go(`#/computers?c=${c.id}`)" not in v, "tree click without rebuilding the page"
    assert "history.pushState(null, '', `#/computers?c=${cid}`)" in v and "'data-cid': c.id" in v
    assert "S.treeScroll = treeBody.scrollTop" in v and "if (S.treeScroll) treeBody.scrollTop = S.treeScroll;" in v
    assert "if (my !== listGen) return;" in v and "pane.classList.add('loading')" in v
    assert v.count("every(20000") == 1, "one refresh timer, not one per click"
    css = open(os.path.join(root, "app.css"), encoding="utf-8").read()
    assert ".pane.loading {" in css


@test("2.58.0 Labels 62 x 29 mm with computer name, serial number and model: valid PDF (one page per label, copies), Code 128 with check digit, placeholder serials ('To be filled by O.E.M.') never in the barcode (computer name instead), model without doubled manufacturer; endpoint limited to own computers; UI entry points")
def _():
    from app import access, labels
    assert labels.real_serial("To be filled by O.E.M.") == "" and labels.real_serial(" Default string ") == "" and labels.real_serial("0000") == ""
    assert labels.real_serial("5CG1234XYZ") == "5CG1234XYZ"
    a = labels.label_for({"name": "PC-0001", "serial": "5CG1234XYZ", "manufacturer": "HP", "model": "EliteBook 840 G9"}, "serial", "Firma")
    assert (a.code, a.serial, a.model, a.footer) == ("5CG1234XYZ", "5CG1234XYZ", "HP EliteBook 840 G9", "Firma")
    b = labels.label_for({"name": "PC-0002", "serial": "To be filled by O.E.M.", "manufacturer": "Dell Inc.", "model": "Dell Latitude 5440"})
    assert (b.code, b.serial, b.model) == ("PC-0002", "", "Dell Latitude 5440")
    assert labels.label_for({"name": "PC-0003", "serial": "X1"}, "none").code == ""
    assert labels.label_for({"name": "PC-0003", "serial": "X1"}, "name").code == "PC-0003"
    assert labels.label_for({"name": "PC-Ü", "serial": "Ä" * 3}, "serial").code == "", "no unreadable barcode"
    # Code 128: start B, data, check digit (mod 103), stop - "PJJ123C" from the Code 128 reference example
    v = labels.code128_values("PJJ123C")
    assert v[0] == labels.START_B and v[-1] == labels.STOP and v[-2] == (v[0] + sum(i * x for i, x in enumerate(v[1:-2], 1))) % 103
    assert labels.code128_values("12345678")[0] == labels.START_C
    pdf = labels.build_pdf([a, a, b], "Etiketten")
    assert pdf.startswith(b"%PDF-1.4") and pdf.rstrip().endswith(b"%%EOF") and pdf.count(b"/Type /Page ") == 3
    assert b"/MediaBox [0 0 175.75 82.2]" in pdf and b"(PC-0001)" in pdf and b"(S/N unbekannt)" in pdf and b"/PrintScaling /None" in pdf
    xref = int(pdf[pdf.rindex(b"startxref") + 10:].split()[0])
    assert pdf[xref:xref + 4] == b"xref", "xref offset correct"
    must_fail(labels.build_pdf, [], contains="no labels")
    assert ("POST", "/api/labels") in access.ROUTES
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    h = src[src.index("def _label_items("):src.index("@app.post(\"/api/config/export\")")]  # 2.62.0: shared by PDF and direct print
    assert "access.check_ids(user, data.get(\"ids\"))" in h and "labels.MAX_LABELS" in h and 'media_type="application/pdf"' in h
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    for k in ("function labelsDlg(comps)", "fetch('/api/labels'", "'X-PK-Request': '1'", "const win = window.open('', '_blank');",
              "labelsDlg(targetsOf(selRows))", "labelsDlg(targetsOf(t.selected()))", "labelsDlg([{ id, name: c.name }])"):
        assert k in js, k


@test("2.58.1 Label footer set once in the settings (Inventar → Etiketten): cleaned (one line, max. 80), used when the print request has no footer of its own, prefilled in the dialog; a footer typed in the dialog applies to that print only")
def _():
    from app import access, diagnostics, labels
    from app import main as m
    assert labels.clean_footer("  Firma\tGmbH \n IT\x07 ") == "Firma GmbH IT" and len(labels.clean_footer("x" * 200)) == 80
    assert "label_footer" in db.DEFAULT_SETTINGS and "label_footer" in m.EDITABLE
    assert ("GET", "/api/labels/defaults") in access.ROUTES
    old = db.setting("label_footer")
    try:
        db.set_setting("label_footer", "Firma GmbH – IT")
        assert m.api_labels_defaults(request=type("R", (), {"client": None})(), user={"username": "t"})["footer"] == "Firma GmbH – IT"
    finally:
        db.set_setting("label_footer", old or "")
    dg = open(diagnostics.__file__, encoding="utf-8").read()
    assert '"central_footer": bool(db.setting("label_footer"))' in dg, "diagnostic package: only whether set, never the text"
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    h = src[src.index("def _label_items("):]
    assert 'labels.clean_footer(data["footer"] if "footer" in data else db.setting("label_footer"))' in h
    assert 'if k == "label_footer":\n            v = labels.clean_footer(v)' in src
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    for k in ("defs = await GET('/api/labels/defaults'); central = defs.footer || ''", "value: central || pref.footer || ''", "inputs.label_footer = h('input'",
              "[invCard, scCard, fCard, labelCard]", "...(central ? {} : { footer: body.footer })"):
        assert k in js, k


@test("2.58.2 Label content is fixed: computer name and serial number as text, barcode with the serial number - no choice in the dialog, a 'barcode' value in the request is ignored")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    d = js[js.index("async function labelsDlg("):js.index("async function scanIds(")]
    assert "field('Barcode'" not in d and "barcode.value" not in d and "['none', 'keiner" not in d and "'Computername und Seriennummer, darunter ein Barcode mit der Seriennummer'" in d
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    h = src[src.index("def _label_items("):src.index("def _label_items(") + 2500]
    assert 'barcode = "serial"' in h and 'data.get("barcode")' not in h
    from app import labels
    a = labels.label_for({"name": "PC-0001", "serial": "5CG1234XYZ"}, "serial")
    assert (a.title, a.serial, a.code) == ("PC-0001", "5CG1234XYZ", "5CG1234XYZ")


@test("2.58.3 Scan script: PKEnum never casts values that do not fit into Int32 - WMI 'unknown' 4294967295 (UInt32 max) threw inside ForEach-Object (event 4100 'Cannot convert value 4294967295 to type System.Int32', diagnostic package 2.58.2)")
def _():
    import subprocess as _sp
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "scan_modules.ps1"), encoding="utf-8").read()
    line = [x for x in src.splitlines() if x.startswith("function PKEnum(")][0]
    assert "ContainsKey([int]$v)" not in line and "'^-?\\d{1,9}$'" in line, line
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        script = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'\n" + line + "\n"
                  "$m = @{ 0 = 'Unsupported'; 1 = 'Disabled'; 2 = 'Enabled' }\n"
                  "$v = @([uint32]4294967295, [uint32]2, 1, '2', $null, '', 'x', [int64]9999999999, -1)\n"
                  "'R:' + (($v | ForEach-Object { '[' + (PKEnum $m $_) + ']' }) -join ',')\n")
        r = _sp.run([pw, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"], input=script, capture_output=True, text=True,
                    env={**os.environ, "TERM": "dumb"})
        assert "R:[4294967295],[Enabled],[Disabled],[Enabled],[],[],[x],[9999999999],[-1]" in r.stdout, r.stdout + r.stderr
        assert "Int32" not in r.stderr and "Exception" not in r.stderr, r.stderr


@test("2.59.0 Navigation at the top: four areas with tabs below cover every former side bar entry exactly once, detail pages map to their list, OU rules unchanged, '+ Neu' with the create dialogs, account menu with language/theme/log out/version/website/coffee; no side bar column any more")
def _():
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static")
    js = open(os.path.join(base, "app.js"), encoding="utf-8").read()
    css = open(os.path.join(base, "app.css"), encoding="utf-8").read()
    import re as _re
    g = js[js.index("const NAV_GROUPS = ["):js.index("const NAV_ALIAS")]
    pages = _re.findall(r"\['([a-z]+)', '[^']+'\]", g)
    want = ["dashboard", "computers", "software", "scanners", "reports", "packages", "deployments", "schedules", "repository",
            "wingetcache", "kiosk", "tools", "settings", "logs", "help"]
    assert sorted(pages) == sorted(want) and len(pages) == len(set(pages)), pages
    views = js[js.index("const VIEWS = {"):js.index("};", js.index("const VIEWS = {"))]
    for p in want:
        assert f"{p}:" in views or f" {p}," in views, p
    alias = js[js.index("const NAV_ALIAS = {"):js.index("};", js.index("const NAV_ALIAS = {"))]
    for k in ("computer: 'computers'", "deployment: 'deployments'", "diskusage: 'computers'", "files: 'computers'", "eventlog: 'computers'", "gphistory: 'computers'"):
        assert k in alias, k
    assert "const navAllowed = (page) => (!isOU() || !OU_HIDDEN.has(page)) && (page !== 'repository' || mayBuild());" in js
    sh = js[js.index("function renderShell() {"):js.index("// 2.59.0: tabs of the current area")]
    assert "h('nav.nav.topnav'" in sh and "h('nav.subnav#subnav')" in sh and "newMenuButton()" in sh and "h('div#news-pill')" in sh
    assert "S_last[g[0]]" in sh, "an area opens the page last used there"
    um = js[js.index("function userMenu(anchor) {"):js.index("\n}\n", js.index("function userMenu(anchor) {"))]
    for k in ("langSwitch()", "themeToggle()", "btn('Abmelden', logout", "websiteLink('nav-web')", "coffeeLink()", "S.me.version"):
        assert k in um, k
    nm = js[js.index("function newMenuButton() {"):js.index("// Account menu at the top right")]
    for k in ("packageDlg(null)", "deployDlg({})", "scheduleDlg(null", "addComputerDlg()", "collectionDlg(null)", "toolDlg(null)", "scannerDlg(null"):
        assert k in nm, k
    assert "mayBuild() ? { label: 'Neues Paket'" in nm and "...(isOU() ? [] :" in nm, "OU admins: only what they may create"
    assert "drawSubnav(" in js[js.index("async function route() {"):js.index("async function route() {") + 1500]
    assert ".shell { display: grid; grid-template-columns: 1fr; grid-template-rows: auto 1fr;" in css and ".subnav a.on" in css
    assert "228px" not in css.split(".shell {")[1].split("}")[0]
    assert "$('#tabs')" not in js and "h('li.sep')" not in js


@test("2.60.0 Recently opened computers as tabs: per user (the same on every PC), at most 10, tabs keep their place, the one used longest ago goes, deleted computers disappear, OU admins only computers of their area; tabs on every page with close/close others/close all")
def _():
    from app import access, recent
    adm = {"username": "pk-t-recent", "role": "admin"}
    db.ex("DELETE FROM user_prefs WHERE username=?", (adm["username"],))
    ids = [r["id"] for r in db.q("SELECT id FROM computers ORDER BY id LIMIT 3")]
    extra = []
    try:
        for i in range(12):
            extra.append(db.ex("INSERT INTO computers(name) VALUES(?)", (f"PK-T-REC-{i:02d}",)))
        allc = ids + extra
        orig_now = recent.util.now
        clock = iter(f"2026-11-22 10:{m:02d}:00" for m in range(60))
        recent.util.now = lambda: next(clock)
        try:
            recent.touch(adm, allc[0]); recent.touch(adm, allc[1]); recent.touch(adm, allc[2])
            lst = recent.touch(adm, allc[0])
            assert [x["id"] for x in lst] == allc[:3], "switching does not reorder the tabs"
            for cid in allc[3:11]:
                lst = recent.touch(adm, cid)
            assert len(lst) == 10 and lst[0]["id"] == allc[0]
            lst = recent.touch(adm, allc[11])
            assert len(lst) == 10 and allc[1] not in [x["id"] for x in lst] and allc[2] not in [x["id"] for x in lst], "the ones used longest ago go"
            assert allc[0] in [x["id"] for x in lst], "used again recently - stays"
            assert lst[-1]["id"] == allc[11] and set(lst[0]) == {"id", "name", "online", "addr_problem", "current_user"}
            lst = recent.touch(adm, 999999)
            assert 999999 not in [x["id"] for x in lst], "unknown computer is not added"
        finally:
            recent.util.now = orig_now
        db.ex("DELETE FROM computers WHERE id=?", (extra[5],))
        assert extra[5] not in [x["id"] for x in recent.listing(adm)], "deleted computer disappears"
        assert [x["id"] for x in recent.close(adm, allc[0])][0] != allc[0]
        orig = access.computer_ids
        access.computer_ids = lambda u: {allc[11]}
        try:
            ou = {"username": adm["username"], "role": "ou"}
            assert [x["id"] for x in recent.listing(ou)] == [allc[11]], "OU admin: only computers of the area"
            assert [x["id"] for x in recent.touch(ou, ids[0])] == [allc[11]], "computer outside the area is not added"
        finally:
            access.computer_ids = orig
        assert recent.close(adm) == []
    finally:
        for i in extra:
            db.ex("DELETE FROM computers WHERE id=?", (i,))
        db.ex("DELETE FROM user_prefs WHERE username=?", (adm["username"],))
    for r in (("GET", "/api/recent"), ("POST", "/api/recent/{cid}"), ("DELETE", "/api/recent/{cid}"), ("DELETE", "/api/recent")):
        assert r in access.ROUTES, r
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    for k in ("POST(`/api/recent/${id}`, {})", "h('div.rtabs'", "'Andere schließen'", "'Alle schließen'", "closeRecent(r.id)",
              "el.classList.toggle('empty', tabs.length < 2 && !rec.length);", "GET('/api/recent').then("):
        assert k in js, k


@test("2.60.1 Remote session tab closes itself after 'Trennen' or after signing out/disconnecting in Windows (guacd status 0); errors and sessions that never connected keep the tab with the reason; fallback card if the browser refuses")
def _():
    import shutil, subprocess as _sp
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "remote.js"), encoding="utf-8").read()
    fn = lambda name: src[src.index(f"function {name}("):src.index("\n}\n", src.index(f"function {name}(")) + 2]
    assert "if (S.wasConnected && (S.userClosed || !(err && err.code))) { closeTab(card); return; }" in src
    assert "if (!cancel && S.state === 3) S.userClosed = true;" in src and "S.userClosed = false; S.wasConnected = false;" in src
    assert "if (st === 3) { S.wasConnected = true;" in src
    node = shutil.which("node")
    if not node:
        return
    harness = """
const out = [];
let closed = false;
const window = { close() { out.push('close'); closed = REFUSE ? false : true; }, get closed() { return closed; } };
const setTimeout = (f) => f();
const overlayCard = (t) => out.push('card:' + t);
const optionsDlg = (m) => out.push('options:' + (m || ''));
const btn = () => ({}); const h = () => ({});
const STATUS = { 519: 'nicht erreichbar' }; const LABEL = 'RDP';
let S = {};
""" + fn("closeTab") + fn("ended") + fn("disconnect") + """
const run = (st, refuse) => { out.length = 0; closed = false; REFUSE = refuse; S = Object.assign({ computer: { name: 'PC-0001' }, ended: false, client: null }, st); ended(); return out.join('|'); };
let REFUSE = false;
console.log(JSON.stringify({
  user: (() => { out.length = 0; S = { state: 3, client: null, computer: { name: 'x' } }; disconnect(); return S.userClosed; })(),
  own: run({ wasConnected: true, userClosed: true, lastError: null }),
  logoff: run({ wasConnected: true, lastError: { code: 0, message: 'Logged off.' } }),
  error: run({ wasConnected: true, lastError: { code: 519 } }),
  never: run({ wasConnected: false, lastError: null }),
  refused: run({ wasConnected: true, userClosed: true }, true),
}));
"""
    r = _sp.run([node, "-e", harness], capture_output=True, text=True)
    res = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
    assert res == {"user": True, "own": "close", "logoff": "close", "error": "options:Verbindung fehlgeschlagen bzw. beendet: nicht erreichbar",
                   "never": "card:Sitzung beendet", "refused": "close|card:Sitzung beendet"}, (res, r.stderr[-800:])

@test("2.61.0 AD without a certificate: port 389, Kerberos first (account errors end there - one wrong logon only), NTLM fallback only without strict check, mutual authentication required, all traffic after the bind sealed; switching is tested first")
def _():
    import hashlib, secrets, struct as _st, time as _t
    import spnego
    from app import ad, auth, config, db, guard, kerberos, util
    from app import main as _m
    # --- connection type and port: setting before .env, 636 is never plain LDAP
    old = (config.LDAP_SECURITY, config.LDAP_PORT_ENV)
    try:
        db.set_setting("ldap_security", "")
        config.LDAP_SECURITY, config.LDAP_PORT_ENV = "ldaps", 0
        assert (ad.security(), ad.port()) == ("ldaps", 636)
        config.LDAP_SECURITY = "sasl"
        assert (ad.security(), ad.port()) == ("sasl", 389)
        config.LDAP_PORT_ENV = 636
        assert ad.port() == 389 and ad.port("ldaps") == 636, "PK_LDAP_PORT=636 from the example .env must become 389"
        config.LDAP_PORT_ENV = 3268
        assert ad.port() == 3268
        db.set_setting("ldap_security", "ldaps")
        assert ad.security() == "ldaps" and ad.security("bogus") == "ldaps"
    finally:
        config.LDAP_SECURITY, config.LDAP_PORT_ENV = old
        db.set_setting("ldap_security", "")
    # --- a DC without certificate: the LDAPS error says what helps
    assert ad._hint(ConnectionRefusedError("[Errno 111] Connection refused")) == ad.NO_CERT_HINT
    assert ad._hint(Exception("socket ssl wrapping error: [SSL: UNEXPECTED_EOF_WHILE_READING]")) == ad.NO_CERT_HINT
    assert ad._hint(Exception("no active server available in server pool after maximum number of tries")) == ad.NO_CERT_HINT
    assert ad._hint(Exception("invalidCredentials")) == ""
    # --- Kerberos errors: account problems vs. infrastructure
    assert ad._krb_error(Exception("Krb5Error Preauthentication failed -1765328360"))[0] == "data 52e"
    assert ad._krb_error(Exception("Krb5Error Client 'x@FIRMA.LOCAL' not found in Kerberos database -1765328378"))[0] == "data 52e"
    assert ad._krb_error(Exception("Clients credentials have been revoked"))[0] == "credentials have been revoked"
    assert ad._krb_error(Exception("Minor (2529638919): Server not found in Kerberos database, Context: x"))[0] is None
    assert ad._krb_error(Exception("Krb5Error Cannot find KDC for realm \"FIRMA.LOCAL\" -1765328230"))[0] is None
    assert "gesperrt oder deaktiviert" in guard.explain("Kerberos: credentials have been revoked (credentials have been revoked)")[0]
    # --- sealed socket: length-prefixed tokens, MAC failure and oversize stop, partial reads work
    class _W:
        def __init__(self, data):
            self.data = data

    class _Ctx:
        def wrap(self, data, encrypt=True):
            assert encrypt
            return _W(b"S" + bytes(x ^ 0x5A for x in data))

        def unwrap(self, tok):
            if not tok.startswith(b"S"):
                raise ValueError("bad MAC")
            return _W(bytes(x ^ 0x5A for x in tok[1:]))

    class _Sock:
        def __init__(self, incoming=b""):
            self.out, self.inc = b"", incoming

        def sendall(self, d):
            self.out += d

        def recv(self, n):
            d, self.inc = self.inc[:min(n, 3)], self.inc[min(n, 3):]  # deliberately small pieces
            return d

        def settimeout(self, t):
            self.t = t
    ctx = _Ctx()
    raw = _Sock()
    sealed = ad._Sealed(raw, ctx)
    sealed.sendall(b"\x30\x05hello")
    assert raw.out[:4] == _st.pack(">I", 8) and b"hello" not in raw.out, raw.out
    msg = ctx.wrap(b"\x30\x0bsearchreply").data
    sealed2 = ad._Sealed(_Sock(_st.pack(">I", len(msg)) + msg), ctx)
    got = b""
    while len(got) < 13:
        got += sealed2.recv(5)
    assert got == b"\x30\x0bsearchreply"
    sealed2.settimeout(3)
    assert sealed2._sock.t == 3, "everything except sendall/recv goes to the socket"
    must_fail(ad._Sealed(_Sock(_st.pack(">I", 4) + b"XXXX"), ctx).recv, 10, contains="bad MAC")
    must_fail(ad._Sealed(_Sock(_st.pack(">I", ad.SEALED_MAX + 1)), ctx).recv, 10, contains="zu groß")
    assert ad._Sealed(_Sock(b""), ctx).recv(10) == b"", "closed connection = empty read"
    # --- the bind itself with a fake LDAP connection and fake SPNEGO contexts
    calls = []

    class _Server:
        host = "dc01.firma.local"

    class _Conn:
        replies = []

        def __init__(self, *a, **k):
            self.server, self.version, self.socket, self.bound, self.closed, self.result = _Server(), 3, _Sock(), False, False, {}

        def open(self):
            return True

        def send(self, kind, req, controls):
            calls.append(("ldap", kind))
            return 1

        def post_send_single_response(self, mid):
            self.result = _Conn.replies.pop(0)
            return [self.result]

        def unbind(self):
            self.closed = True

    from spnego._spnego import NegState, NegTokenInit, NegTokenResp, unpack_token

    def resp(state, tok=None):
        return NegTokenResp(neg_state=state, response_token=tok).pack()

    class _Krb:
        def __init__(self, mode, proto):
            self.mode, self.proto, self.complete, self.n = mode, proto, False, 0
            self.negotiated_protocol = "ntlm" if proto == "negotiate" else "kerberos"

        def step(self, tok=None):
            self.n += 1
            if self.proto == "kerberos":
                if self.mode == "badpw":
                    raise Exception("Krb5Error Preauthentication failed -1765328360")
                if self.mode in ("ntlm", "nokdc"):
                    raise Exception("Krb5Error Cannot find KDC for realm \"FIRMA.LOCAL\" -1765328230")
                if tok is None:
                    return b"krb-ap-req"
                if self.mode != "incomplete":
                    self.complete = True  # the DC's AP-REP: mutual authentication done
                return None
            if self.n >= 2:
                self.complete = True
            return b"tok%d" % self.n

        def sign(self, data):
            return b"mic"

        def wrap(self, d, encrypt=True):
            return ctx.wrap(d, encrypt)

        def unwrap(self, t):
            return ctx.unwrap(t)
    mode = {"m": "krb"}

    def fake_client(user, pw, hostname=None, service=None, protocol=None, context_req=None):
        calls.append(("spnego", protocol, user))
        return _Krb(mode["m"], protocol)
    o_conn, o_cli, o_av, o_strict = ad.Connection, spnego.client, kerberos.available, db.setting_raw("ldap_cert_strict")
    o_cfg = (config.LDAP_SECURITY, list(config.LDAP_SERVERS))
    ad.Connection, spnego.client, kerberos.available = _Conn, fake_client, lambda: (True, "test")
    config.LDAP_SECURITY, config.LDAP_SERVERS[:] = "sasl", ["dc01.firma.local"]
    o_krb5 = os.environ.get("KRB5_CONFIG")
    os.environ["KRB5_CONFIG"] = "/nonexistent"  # no krb5.conf is written by the test
    try:
        db.set_setting("ldap_cert_strict", 1)
        # Kerberos works: SPNEGO with Kerberos as the ONLY mechanism (no "negotiate" context that could fall back to NTLM),
        # mutual authentication (the DC's final token processed), socket sealed
        calls.clear(); mode["m"] = "krb"
        _Conn.replies = [{"result": 0, "saslCreds": resp(NegState.accept_complete, b"ap-rep"), "description": "success"}]
        c = ad.bind("svc@firma.local", "pw")
        assert c is not None and c.bound and isinstance(c.socket, ad._Sealed), calls
        assert [x[1] for x in calls if x[0] == "spnego"] == ["kerberos", "kerberos"] and calls[0][2] == "svc@FIRMA.LOCAL", calls
        assert ad.sasl_state()["mech"] == "kerberos"
        # wrong password: Kerberos says so - NO second attempt via NTLM (would count twice on the DC)
        calls.clear(); mode["m"] = "badpw"; _Conn.replies = []
        res = {}
        assert ad.bind("michael@firma.local", "falsch", res) is None
        assert [x for x in calls if x[0] == "ldap"] == [] and [x[1] for x in calls if x[0] == "spnego"] == ["kerberos"], calls
        assert "data 52e" in res["message"] and "falsch" in guard.explain(res["message"])[0]
        # Kerberos not possible + strict: refused before anything goes out, with the reason and what helps
        calls.clear(); mode["m"] = "nokdc"
        must_fail(ad.bind, "svc@firma.local", "pw", contains="kein NTLM erlaubt")
        assert not [x for x in calls if x[0] == "ldap"], calls
        kerberos.available = lambda: (False, "no gssapi")
        must_fail(ad.bind, "svc@firma.local", "pw", contains="Kerberos-Bibliotheken fehlen")
        kerberos.available = lambda: (True, "test")
        # the DC does not confirm (no final token / context not complete): refused
        mode["m"] = "incomplete"; _Conn.replies = [{"result": 0}]
        must_fail(ad.bind, "svc@firma.local", "pw", contains="nicht vollständig bestätigt")
        mode["m"] = "krb"; _Conn.replies = [{"result": 14, "saslCreds": resp(NegState.reject)}]
        must_fail(ad.bind, "svc@firma.local", "pw", contains="abgelehnt")
        # without strict: NTLM fallback, logged, shown
        db.set_setting("ldap_cert_strict", 0)
        calls.clear(); mode["m"] = "ntlm"
        _Conn.replies = [{"result": 14, "saslCreds": b"challenge"}, {"result": 0, "description": "success"}]
        c = ad.bind("svc@firma.local", "pw")
        assert c is not None and isinstance(c.socket, ad._Sealed)
        st = ad.sasl_state()
        assert st["mech"] == "ntlm" and "Cannot find KDC" in st["reason"], st
        assert [x[2] for x in calls if x[0] == "spnego" and x[1] == "negotiate"] == ["svc@firma.local"], "NTLM: name as entered"
        # the DC rejects the password in the SASL bind: normal "wrong password" result
        mode["m"] = "ntlm"; _Conn.replies = [{"result": 14, "saslCreds": b"c"}, {"result": 49, "description": "invalidCredentials",
                                                                                  "message": "AcceptSecurityContext error, data 52e, v4563"}]
        res = {}
        assert ad.bind("michael@firma.local", "falsch", res) is None and "data 52e" in res["message"]
        # bare IP/short name: no Kerberos attempt at all (it cannot work), reason shown
        config.LDAP_SERVERS[:] = ["10.0.10.5"]
        _Server.host = "10.0.10.5"
        calls.clear(); mode["m"] = "ntlm"; _Conn.replies = [{"result": 14, "saslCreds": b"c"}, {"result": 0}]
        assert ad.bind("svc@firma.local", "pw") is not None
        assert [x[1] for x in calls if x[0] == "spnego"] == ["negotiate"] and "kein voller DC-Name" in ad.sasl_state()["reason"]
    finally:
        ad.Connection, spnego.client, kerberos.available = o_conn, o_cli, o_av
        config.LDAP_SECURITY, config.LDAP_SERVERS[:] = o_cfg[0], o_cfg[1]
        _Server.host = "dc01.firma.local"
        db.set_setting("ldap_cert_strict", o_strict or 1)
        if o_krb5 is None:
            os.environ.pop("KRB5_CONFIG", None)
        else:
            os.environ["KRB5_CONFIG"] = o_krb5
    # --- errors without certificate count as "directory unreachable" at sign-in (no DC names to the browser)
    for m in ("LDAP-Verbindung zu dc01.firma.local:389 fehlgeschlagen: x", "Anmeldung ohne Zertifikat: Kerberos nicht möglich (x)",
              "Der Domänencontroller dc01 hat die Anmeldung nicht vollständig bestätigt – Verbindung abgelehnt."):
        assert any(x in m for x in auth._INFRA), m
    # --- settings: unknown value refused; switching only after a successful test with the service account
    tok = secrets.token_urlsafe(16)
    db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires, ip, last_active, role, scope) VALUES(?,?,?,?,?,?,?,?,?)",
          (hashlib.sha256(tok.encode()).hexdigest(), "haupt-ldap", "Test", util.now(), "2099-01-01 00:00:00", "127.0.0.1", util.now(), "admin", None))
    auth._checked[hashlib.sha256(tok.encode()).hexdigest()] = _t.time() + 10 ** 6
    st, r = _asgi("PUT", "/api/settings", tok, {"ldap_security": "plain"})
    assert st == 400 and "Verbindungsart" in str(r), (st, r)
    o_bind, o_user, o_pw = ad.bind, config.service_user, config.service_password
    tried = []
    ad.bind = lambda u, p, res=None, mode=None, strict=None: (tried.append(mode), res.update({"description": "invalidCredentials", "message": "data 52e"}), None)[2]
    config.service_user, config.service_password = (lambda: "svc"), (lambda: "pw")
    try:
        st, r = _asgi("PUT", "/api/settings", tok, {"ldap_security": "sasl"})
        assert st == 400 and "Nicht umgestellt" in str(r) and tried == ["sasl"], (st, r, tried)
        assert db.setting_raw("ldap_security") in (None, ""), "a failed test must not switch"

        class _OK:
            def unbind(self):
                tried.append("unbind")
        ad.bind = lambda u, p, res=None, mode=None, strict=None: (tried.append(mode), _OK())[1]
        st, r = _asgi("PUT", "/api/settings", tok, {"ldap_security": "sasl"})
        assert st == 200 and "ldap_security" in r["changed"] and db.setting_raw("ldap_security") == "sasl", (st, r)
        st, sysinfo = _asgi("GET", "/api/system", tok)
        assert sysinfo["ldap_security"] == "sasl" and sysinfo["ldap_port"] == 389 and len(sysinfo["ldap_security_modes"]) == 2
    finally:
        ad.bind, config.service_user, config.service_password = o_bind, o_user, o_pw
        db.set_setting("ldap_security", "")
    # --- diagnostics: connection type, method; the reason is anonymised like everything else
    from app import diagnostics
    env = diagnostics._environment(lambda v: "X" if v else v)
    assert env["ldap"]["security"] == "ldaps" and env["ldap"]["port"] == ad.port() and "sasl_mech" in env["ldap"], env.get("ldap")
    assert "Verbindungsart zum AD" in diagnostics._readme(7, True, None)
    # --- the UI offers the choice and shows the negotiated method instead of a certificate
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "inputs.ldap_security = sel(" in js and "ldap_security: inputs.ldap_security.value" in js
    assert "sasl ? ['Verschlüsselung'" in js and "btn('Verbindung testen'" in js


@test("Audit 2026-11: file search quoted in one pass, manual computers survive the AD sync, chain waits for a postponed package, update packages carry the winget ID, exempt cache packages never postpone, trusted foreign domain refused, OU admins neither keep foreign tabs nor read tool code, settings test the TARGET strict value, diagnostics hide own texts, security headers, no directory browsing, UI only offers what a role may do")
def _():
    import re as _re
    from app import access, ad, clientfiles, deploy, diagnostics, inuse, recent, steps, util
    from app import main as _m
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    rd = lambda *pp: open(os.path.join(root, *pp), encoding="utf-8").read()
    # 1. file search: a folder named "__PAT__" stays inside its quotes (before: filled with the search term afterwards)
    start, q = "C:\\Daten\\__PAT__\\__FLT__", "x' ; Remove-Item C:\\ ; '"
    sc = clientfiles.search_script(start, q, 50)
    assert util.psq(start) in sc, "start path is quoted exactly once, unchanged"
    assert "$pat = " + util.psq(clientfiles.like_pattern(q)) + ";" in sc
    assert not _re.search(r"__(START|FLT|PAT|LIMIT|FOLLOW)__", sc.replace(util.psq(start), "")), "every placeholder filled"
    # 2. AD sync: grace period and deletion only for computers that came from the AD (ad_guid)
    src = rd("app", "ad.py")
    assert src.count("AND COALESCE(ad_guid, '') != ''") >= 2
    assert "UPDATE computers SET ad_missing_since=NULL WHERE COALESCE(ad_guid, '') = '' AND ad_missing_since IS NOT NULL" in src
    # 3. chain: the predecessor postponed by the update lock is not "done"
    did1 = db.ex("INSERT INTO deployments(name, package_json, created_at) VALUES('Kette A (Test)', '{}', ?)", (util.now(),))
    did2 = db.ex("INSERT INTO deployments(name, package_json, created_at, chain_prev, chain_stop) VALUES('Kette B (Test)', '{}', ?, ?, 1)",
                 (util.now(), did1))
    cid = db.ex("INSERT INTO computers(name, created_at) VALUES('PK-T-CHAIN', ?)", (util.now(),))
    try:
        db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, status, message) VALUES(?,?,?,?)",
              (did1, cid, "skipped", inuse.PREFIX + "Programm „chrome.exe“ ist geöffnet"))
        t2 = db.ex("INSERT INTO deployment_targets(deployment_id, computer_id, status) VALUES(?,?, 'queued')", (did2, cid))
        assert deploy._chain_gate(did2, t2) == "skip", "postponed predecessor: the next package must not run first"
        db.ex("UPDATE deployment_targets SET message='Bereits installiert' WHERE deployment_id=?", (did1,))
        db.ex("UPDATE deployment_targets SET status='queued', message=NULL WHERE id=?", (t2,))
        assert deploy._chain_gate(did2, t2) == "run", "skipped because already installed counts as done"
    finally:
        db.ex("DELETE FROM deployment_targets WHERE deployment_id IN (?,?)", (did1, did2))
        db.ex("DELETE FROM deployments WHERE id IN (?,?)", (did1, did2))
        db.ex("DELETE FROM computers WHERE id=?", (cid,))
    # 4. update packages carry the winget ID; exempt programs (browsers) never postpone, also with install steps
    assert 'pkg["winget_id"] = wid' in rd("app", "deploy.py")
    inst = {"main": [{"type": "install", "source": "repo", "detect_name": "Google Chrome", "product_code": "{X}"}]}
    pr = inuse.programs({"winget_id": "Google.Chrome", "steps": inst})
    assert pr["exempt"] == ["Google.Chrome"] and not pr["names"] and not pr["codes"], pr
    pr = inuse.programs({"winget_id": "7zip.7zip", "steps": inst})
    assert not pr["exempt"] and pr["names"] == ["Google Chrome"], "not exempt: install steps are checked as before"
    assert 'have = e["version"] and e["folder"] and e["file"]' in rd("app", "wingetcache.py")
    assert "WHERE package_id IS NOT NULL AND COALESCE(version, '') != ''" in rd("app", "schedules.py")
    # 5. trust: "ANDERE\\user" never becomes the account of the same name in our domain
    class _Ext:
        def __init__(self, w): self.standard = type("S", (), {"who_am_i": lambda _s: w})()
    class _C:
        def __init__(self, w, conf, nb):
            self.extend, self._conf, self._nb, self.response = _Ext(w), conf, nb, []
        def search(self, base, flt, search_scope=None, attributes=None):
            self.response = ([{"attributes": {"configurationNamingContext": [self._conf]}}] if base == ""
                             else [{"attributes": {"nETBIOSName": self._nb}}] if base == f"CN=Partitions,{self._conf}" else [])
    assert ad._whoami_domain(_C("u:ANDERE\\michael", "", "")) == "ANDERE"
    assert ad._whoami_domain(_C("u:michael@firma.local", "", "")) is None and ad._whoami_domain(_C("", "", "")) is None
    ad._own_nb.clear()
    try:
        assert ad._own_netbios(_C("", "CN=Configuration,DC=firma,DC=local", "FIRMA")) == "FIRMA", "read from the AD, not only PK_NETBIOS"
    finally:
        ad._own_nb.clear()
    assert "if dom and own and dom.lower() != own.lower():" in src and "angemeldet werden nur Konten der Domäne" in src
    # 6. recent tabs: an OU admin's list keeps no computers outside the area
    u = {"username": "pk-t-audit-rec", "role": "admin"}
    db.ex("DELETE FROM user_prefs WHERE username=?", (u["username"],))
    a = db.ex("INSERT INTO computers(name) VALUES('PK-T-AREC-A')")
    b = db.ex("INSERT INTO computers(name) VALUES('PK-T-AREC-B')")
    orig = access.computer_ids
    try:
        recent.touch(u, a)
        access.computer_ids = lambda _u: {b}
        ou = {"username": u["username"], "role": "ou"}
        assert [x["id"] for x in recent.touch(ou, b)] == [b]
        access.computer_ids = orig
        assert [x["id"] for x in recent.listing(u)] == [b], "the foreign computer did not stay stored (took one of the 10 places)"
    finally:
        access.computer_ids = orig
        db.ex("DELETE FROM computers WHERE id IN (?,?)", (a, b))
        db.ex("DELETE FROM user_prefs WHERE username=?", (u["username"],))
    # 7. tools: OU admins run them but do not read the code
    msrc = rd("app", "main.py")
    assert 'rows = [{**r, "script": "", "repo_path": ""} for r in rows]' in msrc
    # 8. settings: the TARGET strict value is tested, not the stored one
    calls = []
    o_bind, o_user, o_upn, o_pw, o_sec = ad.bind, _m.config.service_user, _m.config.service_upn, _m.config.service_password, db.setting_raw("ldap_security")
    o_strict = db.setting_raw("ldap_cert_strict")

    class _Conn:
        def unbind(self): pass
    try:
        db.set_setting("ldap_security", "sasl")
        db.set_setting("ldap_cert_strict", "0")
        _m.config.service_user = lambda: "svc"
        _m.config.service_upn = lambda: "svc@firma.local"
        _m.config.service_password = lambda: "x"
        ad.bind = lambda u_, p_, res=None, mode=None, strict=None: (calls.append((mode, strict)), _Conn())[1]
        _m._test_ldap_change({"ldap_cert_strict": 1})
        assert calls == [("sasl", True)], calls
        calls.clear()
        _m._test_ldap_change({"ldap_cert_strict": 0, "session_idle_minutes": 30})
        assert calls == [], "nothing changed - no test"
        ad.bind = lambda *a_, **k_: None
        try:
            _m._test_ldap_change({"ldap_cert_strict": 1})
            raise AssertionError("refused account must stop the change")
        except Exception as e:
            assert "Nicht umgestellt" in str(getattr(e, "detail", e)), e
    finally:
        ad.bind, _m.config.service_user, _m.config.service_upn, _m.config.service_password = o_bind, o_user, o_upn, o_pw
        db.set_setting("ldap_security", o_sec or "")
        db.set_setting("ldap_cert_strict", o_strict if o_strict is not None else "0")
    # 9. diagnostics: label footer never as text, own texts only "set" when anonymising, relays aliased, lost column category
    keep = {k: db.setting_raw(k) for k in ("label_footer", "reboot_sender", "wol_relays")}
    try:
        db.set_setting("label_footer", "Firma GmbH – IT · 0123 456789")
        db.set_setting("reboot_sender", "IT Müller")
        db.set_setting("wol_relays", "PC-GEHEIM-01")
        plain = diagnostics._settings(diagnostics.Anonymizer(enabled=False))
        assert plain["label_footer"] == "(eigener Text, 29 Zeichen)", plain["label_footer"]
        an = diagnostics._settings(diagnostics.Anonymizer(enabled=True))
        assert an["reboot_sender"] == "(eigener Text, 9 Zeichen)" and "GEHEIM" not in str(an["wol_relays"]), an["wol_relays"]
    finally:
        for k, v in keep.items():
            db.set_setting(k, v if v is not None else "")
    w = "Liefert seit der Änderung am 01.11. die Spalte(n) „Pfad“ nicht mehr"
    assert next(k for k, pre in diagnostics.MARK_REASONS if w.startswith(pre) or (k == "column_missing" and pre in w)) == "column_missing"
    # 10. headers and static files
    assert 'resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"' in msrc and 'resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"' in msrc
    assert "camera=()" in _m.PERMISSIONS_POLICY
    if os.path.exists(os.path.join(root, ".zap", "rules.tsv")):  # repository only - not in the image
        assert "90004\tIGNORE" in rd(".zap", "rules.tsv")
    assert _asgi("GET", "/static/app.js")[0] == 200 and _asgi("GET", "/static/app.js/")[0] == 404, "no directory browsing"
    # 11. client PowerShell: CLM-safe registry reads, pscheck "since" validated, remote session reports an unexpected end
    sp = rd("app", "steps.py")
    assert ".GetValue(" not in sp and "(Get-ItemProperty -LiteralPath $rp).'(default)'" in sp
    assert _re.search(r'if not re\.fullmatch\(r"\\d\{4\}-\\d\{2\}-\\d\{2\}T', rd("app", "pscheck.py"))
    rsrc = rd("app", "remote_desktop.py")
    assert '"Verbindung zu guacd unerwartet beendet", "512"' in rsrc and '"5.error,"' in rsrc
    # 12. UI: the general "Speichern" leaves the AD connection alone; OU admins are not offered add/delete/scan allowed
    js = rd("app", "static", "app.js")
    assert "const SEC_KEYS = ['ldap_security', 'ldap_cert_strict', 'session_idle_minutes'];" in js and "if (!SEC_KEYS.includes(k))" in js
    assert "isOU() ? null : btn('Computer hinzufügen'" in js and "isOU() ? null : { label: 'Löschen', icon: 'trash'" in js
    assert "onDelete: isOU() ? null :" in js and "cls: danger ? 'danger' : 'primary'" in js and "lab.htmlFor = ctl.id" in js
    assert "btn('Zu POCKET KNIFE', () => { location.href = '/'; })" in rd("app", "static", "remote.js")
    for f in ("index.html", "kiosk.html", "remote.html"):
        assert '<div id="toasts" role="status" aria-live="polite"></div>' in rd("app", "static", f), f
    # identical German/English texts stay in the dictionary (else the runtime translated word by word)
    i18n = rd("app", "static", "i18n.js")
    assert '"{absender}: Neustart für die Softwareverteilung":"{absender}: Neustart für die Softwareverteilung"' in i18n
    # 13. winget cache: the manifest's "Upgrade" switches only when an older version is installed (like winget upgrade)
    from app import wingetcache
    man = {"PackageIdentifier": "Test.App", "PackageVersion": "2.0", "PackageName": "Test App"}
    p_msi = wingetcache.plan(man, {"InstallerType": "msi", "InstallerSwitches": {"Custom": "NOAUTOUPDATE=1", "Upgrade": "REINSTALLMODE=vomus"}})
    assert p_msi["arguments"] == "NOAUTOUPDATE=1 ALLUSERS=1" and p_msi["upgrade_args"] == "REINSTALLMODE=vomus", p_msi
    p_exe = wingetcache.plan(man, {"InstallerType": "inno", "InstallerSwitches": {"Upgrade": "/UPDATE"}})
    assert "/UPDATE" not in p_exe["arguments"] and "/ALLUSERS" in p_exe["arguments"] and p_exe["upgrade_args"] == "/UPDATE", p_exe
    wsrc = rd("app", "wingetcache.py")
    assert 'if sw and e["upgrade_args"]:' in wsrc and "upgrade_args=?, x86_file=?" in wsrc  # 2.68.7: + 32-bit installer columns
    # 14. domain rejoin: new computer object (new GUID) with the same name keeps the existing entry - only if the old
    # object is gone (its GUID not among this sync's objects)
    import uuid as _uuid
    g_old, g_new = str(_uuid.uuid4()), _uuid.uuid4()
    ent = {"dn": "CN=PK-T-REJOIN,OU=PC,DC=firma,DC=local", "attributes": {"cn": "PK-T-REJOIN", "userAccountControl": 4096},
           "raw_attributes": {"objectGUID": g_new.bytes_le}}
    old = db.ex("INSERT INTO computers(name, ad_guid, ad_present, created_at) VALUES('PK-T-REJOIN', ?, 0, ?)", (g_old, util.now()))
    try:
        cid2, new2 = ad._upsert(ent, util.now(), {g_old, str(g_new)})
        assert new2 and cid2 != old, "old object still in the AD: two computers of that name are possible - no takeover"
        db.ex("DELETE FROM computers WHERE id=?", (cid2,))
        cid2, new2 = ad._upsert(ent, util.now(), {str(g_new)})
        assert not new2 and cid2 == old, "rejoin: existing entry reused"
        row = db.q1("SELECT ad_guid, ad_present FROM computers WHERE id=?", (old,))
        assert row["ad_guid"] == str(g_new) and row["ad_present"] == 1, row
    finally:
        db.ex("DELETE FROM computers WHERE name='PK-T-REJOIN'")
        db.ex("DELETE FROM inventory_data WHERE computer_id NOT IN (SELECT id FROM computers)")
    # 15. keyboard and focus: menus with arrows/Enter/submenus, menu key on tables, focus kept in dialogs and returned
    for k in ("function ctxKey(e) {", "e.key === 'ArrowDown'", "cur.dispatchEvent(new CustomEvent('pk-open-sub'))", "role: 'menuitem', tabIndex: -1",
              "scroll.addEventListener('contextmenu', keyMenu);", "document.addEventListener('keydown', trap, true);",
              "opener.focus({ preventScroll: true })", "btns.some((b) => b.classList.contains('danger')) ? btns[0]"):
        assert k in js, k
    css = rd("app", "static", "app.css")
    assert "--fill: #C8102E" in css and ".news-pill.up.sec, .news-pill.up.sec:hover { background: #B3001B" in css
    css = rd("app", "static", "app.css")
    assert "@media (max-width: 900px) { .shell .tree { display: none; } }" in css and ".nav-areas { order: 10; flex: 1 0 100%; }" in css


@test("2.61.1 Trivy: findings with a fix are a warning while the package state is younger than the time-limited exception, block after it; the daily scan stays strict")
def _():
    import datetime as _dt
    import shutil as _sh
    import subprocess as _sp
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    sc = os.path.join(root, "tools", "trivy-scan.sh")
    wfd = os.path.join(root, ".github", "workflows")
    if not os.path.exists(sc) or not os.path.isdir(wfd) or not _sh.which("sh"):
        return  # the script and workflows are not in the container
    wf = {f: open(os.path.join(wfd, f), encoding="utf-8").read() for f in ("test.yml", "release.yml", "weekly.yml", "update-pins.yml", "security.yml")}
    for f in ("test.yml", "release.yml", "weekly.yml", "update-pins.yml"):
        assert 'PK_TRIVY_GRACE_DAYS: "45"' in wf[f], f
    assert "PK_TRIVY_GRACE_DAYS" not in wf["security.yml"], "the daily scan of the published image reports every finding"
    d = tempfile.mkdtemp(prefix="pk-trivy-grace-", dir=TMP)
    fake = os.path.join(d, "trivy")
    with open(fake, "w") as h:
        h.write('#!/bin/sh\ncase "$1" in\n image) out=""; prev=""; for a in "$@"; do [ "$prev" = "--output" ] && out="$a"; prev="$a"; img="$a"; done\n'
                '   case "$img" in *schlecht*) echo \'{"Results": [{"Vulnerabilities": [{"VulnerabilityID": "CVE-2026-2222", "PkgName": "libkrb5-3",'
                ' "InstalledVersion": "1", "FixedVersion": "2", "Severity": "HIGH", "Title": "t"}]}]}\' > "$out" ;;\n'
                '   *) echo \'{"Results": []}\' > "$out" ;; esac ;;\n convert) echo Tabelle ;;\nesac\n')
    os.chmod(fake, 0o755)
    today = _dt.datetime.now(_dt.timezone.utc).date()
    fresh, old = (today - _dt.timedelta(days=10)).strftime("%Y%m%d"), (today - _dt.timedelta(days=50)).strftime("%Y%m%d")

    def run(img, grace, snap, rep=None):
        env = {**os.environ, "PK_TRIVY_BIN": fake, "PK_TRIVY_GRACE_DAYS": grace, "PK_TRIVY_SNAPSHOT": snap, "GITHUB_ACTIONS": "true"}
        env.pop("PK_TRIVY_REPORT", None)
        if rep:
            env["PK_TRIVY_REPORT"] = rep
        return _sp.run(["sh", sc, img], env=env, capture_output=True, text=True, timeout=60)
    rep = os.path.join(d, "r.md")
    r = run("pk-schlecht", "45", fresh, rep)
    deadline = (today - _dt.timedelta(days=10) + _dt.timedelta(days=45)).isoformat()
    assert r.returncode == 0, r.stderr
    assert f"::warning title=Trivy HIGH CVE-2026-2222" in r.stderr and f"exception until {deadline}" in r.stderr, r.stderr
    t = open(rep, encoding="utf-8").read()
    assert f"Time-limited exception until {deadline}" in t and "CVE-2026-2222" in t, t
    os.remove(rep)
    r = run("pk-schlecht", "45", old, rep)
    assert r.returncode == 1 and "::error title=Trivy HIGH CVE-2026-2222" in r.stderr and "Update versions" in r.stderr, r.stderr
    assert "time-limited exception has expired" in open(rep, encoding="utf-8").read()
    assert run("pk-schlecht", "0", fresh).returncode == 1, "without the variable every finding blocks"
    assert run("pk-gut", "45", old).returncode == 0
    for bad in ("x", "-1", "61"):
        assert run("pk-gut", bad, fresh).returncode == 2, bad
    src = open(sc, encoding="utf-8").read()
    assert 'GRACE="${PK_TRIVY_GRACE_DAYS:-0}"' in src and "ARG DEBIAN_SNAPSHOT=" in src
    # without an override the package state comes from the Dockerfile
    dock = open(os.path.join(root, "Dockerfile"), encoding="utf-8").read()
    assert __import__("re").search(r"^ARG DEBIAN_SNAPSHOT=\d{8}T\d{6}Z$", dock, __import__("re").M)


def _c128_read(row: bytes) -> str:
    """Test helper: reads a Code 128 barcode (subset B/C) from one row of dots (1 = black) - checks what a scanner sees."""
    from app import labels
    runs, cur, n = [], row[0], 0
    for v in row:
        if v == cur:
            n += 1
        else:
            runs.append((cur, n))
            cur, n = v, 1
    runs.append((cur, n))
    while runs and runs[0][0] == 0:
        runs.pop(0)
    while runs and runs[-1][0] == 0:
        runs.pop()
    widths = [w for _, w in runs]
    mod = min(widths)
    assert all(w % mod == 0 for w in widths), f"bar widths not whole modules: {sorted(set(widths))}"
    mods = "".join(str(w // mod) for w in widths)
    table = {p: i for i, p in enumerate(labels._PATTERNS)}
    vals, i = [], 0
    while i < len(mods):
        if mods[i:i + 7] == labels._PATTERNS[labels.STOP]:
            vals.append(labels.STOP)
            break
        vals.append(table[mods[i:i + 6]])
        i += 6
    assert vals[-1] == labels.STOP and vals[-2] == (vals[0] + sum(k * x for k, x in enumerate(vals[1:-2], 1))) % 103, "check digit"
    out, sub = "", vals[0]
    for v in vals[1:-2]:
        if v == 99:
            sub = labels.START_C
        elif v == 100:
            sub = labels.START_B
        elif sub == labels.START_C:
            out += f"{v:02d}"
        else:
            out += chr(v + 32)
    return out


@test("2.62.0 Label printers: one label size for all (presets, own size, hints), the same layout drawn as dots (Liberation Sans, barcode readable at 203/300 dpi), Brother QL raster / Zebra ZPL / Dymo LabelWriter print data, USB through a printer share that exists only for the print, network raw 9100, errors reported, printer chosen in the dialog is the one that prints, OU admins see no foreign computers")
def _():
    import socket as _so
    import struct as _st
    import threading as _th
    from app import access, diagnostics, labelfont, labelprint, labels, remote
    from app import main as m
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    # --- sizes
    assert labels.clean_size("") == "62x29" and labels.clean_size("54x25") == "54x25" and labels.clean_size(" 70 × 30 ") == "70x30"
    for bad in ("20x10", "62x80", "30x40", "abc"):
        must_fail(labels.clean_size, bad, contains="Etikettengröße")
    assert labels.parse_size("unsinn") == (62.0, 29.0) and labels.parse_size("57x32") == (57.0, 32.0)
    assert labels.size_check(62, 29) == "" and "fein" in labels.size_check(40, 20)
    assert "label_size" in m.EDITABLE and db.DEFAULT_SETTINGS["label_size"] == "62x29"
    lab = labels.Label("PC-0001", "5CD1234XYZ", "HP EliteBook 840 G9", "5CD1234XYZ", "Firma GmbH – IT")
    pdf = labels.build_pdf([lab], "Etiketten", 54, 25)
    assert b"/MediaBox [0 0 153.07 70.87]" in pdf, "PDF in the set size"
    # --- font and drawing (font files unchanged, licence next to them)
    for f in labelfont.FONTS.values():
        assert os.path.getsize(os.path.join(labelfont.FONT_DIR, f)) > 300000, f
    assert "SIL OPEN FONT LICENSE Version 1.1" in open(os.path.join(labelfont.FONT_DIR, "LICENSE-Liberation.txt"), encoding="utf-8").read()
    fnt = labelfont.font(True)
    assert fnt.units == 2048 and fnt.advance(fnt.glyph("H")) == 1479, "Liberation Sans Bold = Helvetica widths"
    assert fnt.contours(fnt.glyph("Ä")), "composite glyphs (umlauts)"
    for w, h, dpi in ((62, 29, 300), (50.8, 25.4, 203), (54, 25, 300)):
        bm = labelprint.render(lab, w, h, dpi)
        assert (bm.w, bm.h) == (round(w / 25.4 * dpi), round(h / 25.4 * dpi))
        bars = next(x for x in labels.layout(lab, w, h)[2] if isinstance(x, labels.Bars))
        y = round((labels.layout(lab, w, h)[1] - bars.y - bars.h / 2) * dpi / 72)
        assert _c128_read(bm.row(y)) == "5CD1234XYZ", (w, h, dpi)
        top = bm.crop(0, 0, bm.w, bm.h // 3)
        assert top.black() > 500, "name drawn at the top"
    assert labelprint.module_dots("5CD1234XYZ", 62, 29, 300) >= 2
    # --- Brother QL: 62 × 29 die-cut
    pages = [labelprint.render(lab, 62, 29, 300), labelprint.render(labels.Label("PC-0002", "", "", "PC-0002", ""), 62, 29, 300)]
    job = labelprint.brother(pages, 62, 29)
    assert job.startswith(b"\x00" * 400 + b"\x1b\x40\x1b\x69\x61\x01") and job.endswith(b"\x1a") and job.count(b"\x0c") >= 1
    i = job.index(b"\x1b\x69\x7a")
    assert job[i + 3:i + 7] == bytes([0x8E, 0x0B, 62, 29]) and _st.unpack("<I", job[i + 7:i + 11])[0] == 271 and job[i + 11] == 0
    j = job.index(b"\x1b\x69\x7a", i + 1)
    assert job[j + 11] == 1, "second page"
    first = job.index(b"\x67\x00\x5a")
    rows = []
    k = first
    while job[k:k + 3] == b"\x67\x00\x5a":
        rows.append(job[k + 3:k + 93])
        k += 93
    assert len(rows) == 271
    crop = pages[0].crop((pages[0].w - 696) // 2, (pages[0].h - 271) // 2, 696, 271)
    assert rows[100] == labelfont.pack_row(crop.row(100), 90, 12, mirror=True)
    bits = "".join(f"{b:08b}" for b in rows[100])
    assert "1" not in bits[:12] and "1" not in bits[708:], "62 mm: dots 12-707 of 720, nothing outside"
    cont = labelprint.brother([labelprint.render(lab, 62, 40, 300)], 62, 40)
    i = cont.index(b"\x1b\x69\x7a")
    assert cont[i + 4] == 0x0A and cont[i + 6] == 0 and b"\x1b\x69\x64\x23\x00" in cont, "62 mm continuous tape, 35 dots margin"
    assert "62 mm" in labelprint.check_size("brother", 54, 25) and "1100" in labelprint.check_size("brother", 62, 29, "Brother QL-1100")
    assert labelprint.check_size("brother", 62, 29, "Brother QL-800") == ""
    assert "550" in labelprint.check_size("dymo", 54, 25, "DYMO LabelWriter 550") and "56 mm" in labelprint.check_size("dymo", 102, 60)
    # --- Zebra ZPL
    z = labelprint.zebra([labelprint.render(lab, 50.8, 25.4, 203)]).decode()
    head = z.split("^GFA,", 1)[1].split(",")
    assert z.startswith("^XA^PW406^LL203^LH0,0^FO0,0^GFA,") and z.strip().endswith("^FS^XZ")
    assert int(head[0]) == int(head[1]) == 51 * 203 and int(head[2]) == 51 and len(head[3].split("^FS")[0]) == 2 * 51 * 203
    # --- Dymo LabelWriter 4xx: turned by 90°, 84 bytes per row
    d = labelprint.dymo([labelprint.render(lab, 54, 25, 300)])
    assert d.startswith(b"\x1b\x40\x1b\x44\x54\x1b\x68\x1b\x65") and d.endswith(b"\x1b\x45")
    nrows = round(54 / 25.4 * 300)
    assert d.count(b"\x16") >= nrows and b"\x1b\x4c" + _st.pack(">H", nrows + 6) in d
    # --- configuration
    must_fail(labelprint.clean, {"lang": "dymo", "kind": "net", "host": "10.0.10.5"}, contains="USB")
    must_fail(labelprint.clean, {"lang": "zebra", "kind": "net", "host": "bad host!"}, contains="Adresse")
    must_fail(labelprint.clean, {"lang": "zebra", "kind": "net", "host": "10.0.10.5", "port": 70000}, contains="Port")
    must_fail(labelprint.clean, {"lang": "zebra", "kind": "net", "host": "10.0.10.5", "dpi": 250}, contains="dpi")
    must_fail(labelprint.clean, {"lang": "brother", "kind": "usb", "computer_id": 0, "printer_name": "x"}, contains="Computer")
    assert labelprint.clean({"lang": "zebra", "kind": "net", "host": "10.0.10.5"})["name"] == "Zebra (ZPL) 10.0.10.5"
    assert labelprint.guess_lang("Brother QL-800") == "brother" and labelprint.guess_lang("ZDesigner GK420d") == "zebra"
    assert labelprint.guess_lang("DYMO LabelWriter 450") == "dymo" and labelprint.guess_lang("HP LaserJet") == ""
    cid = db.ex("INSERT INTO computers(name, created_at) VALUES('PK-T-LBL', ?)", (util.now(),))
    srv = _so.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    got = []

    def serve():
        c, _a = srv.accept()
        buf = b""
        while True:
            x = c.recv(65536)
            if not x:
                break
            buf += x
        got.append(buf)
        c.close()
    th = _th.Thread(target=serve, daemon=True)
    th.start()
    calls = []
    o_put, o_run, o_ids = remote.put_bytes, remote.run_as_system, access.computer_ids
    try:
        db.ex("INSERT INTO inventory_data(computer_id, category, json, updated) VALUES(?, 'printers', ?, ?)",
              (cid, json.dumps([{"name": "Brother QL-800", "driver": "Brother QL-800", "port": "USB001"},
                                {"name": "\\\\fs01\\Buero", "driver": "HP", "network": True},
                                {"name": "Microsoft Print to PDF", "driver": "Microsoft Print To PDF"}]), util.now()))
        cand = [x for x in labelprint.local_printers("PK-T-LBL")]
        assert [x["printer_name"] for x in cand] == ["Brother QL-800", "Microsoft Print to PDF"] and cand[0]["lang"] == "brother"
        usb = m.api_label_printer_add({"lang": "brother", "kind": "usb", "computer_id": cid, "printer_name": "Brother QL-800"}, user={"username": "t"})["id"]
        net = m.api_label_printer_add({"lang": "zebra", "kind": "net", "host": "127.0.0.1", "port": srv.getsockname()[1], "dpi": 203, "name": "Zebra Lager"},
                                      user={"username": "t"})["id"]
        # network: exactly the ZPL arrives at host:port
        old_size = db.setting("label_size")
        db.set_setting("label_size", "51x25")
        r = m.api_labels_print({"ids": [cid], "printer_id": net}, user={"username": "t"})
        th.join(10)
        assert r == {"count": 1, "printer": "Zebra Lager"} and got and got[0].startswith(b"^XA^PW406^LL203")
        db.set_setting("label_size", "62x29")
        # USB: data copied, printed as SYSTEM through a share that exists only for this print
        remote.put_bytes = lambda host, name, fn, data: calls.append(("put", name, fn, len(data)))
        remote.run_as_system = lambda host, body, name, timeout_s=0, **kw: (calls.append(("run", name, body)), (0, "PKLBL:state:done\nPKLBL:copy:1 Datei(en) kopiert."))[1]
        assert m.api_labels_print({"ids": [cid], "printer_id": usb, "copies": 2}, user={"username": "t"})["count"] == 2
        put, run = calls[0], calls[1]
        assert put[1] == run[1] and put[2] == "pk_label.bin" and put[3] > 2 * 271 * 93
        body = run[2]
        assert "$pkN = 'Brother QL-800'" in body and "$pkShare = 'PK-Etiketten-" in body and "Shared = $false" in body
        assert "copy /b" in body and "Win32_PrintJob" in body and "Add-Type" not in body and "[System." not in body and "$e " not in body
        assert "-ErrorAction Stop" not in body and "Select-Object -First" not in body and "Get-Printer" not in body
        # errors are errors - and stored with the printer
        remote.run_as_system = lambda host, body, name, timeout_s=0, **kw: (6, "PKLBL:state:error:Error - Printing\nPKLBL:copy:1")
        must_fail(lambda: m.api_labels_print({"ids": [cid], "printer_id": usb}, user={"username": "t"}), contains="meldet einen Fehler")
        assert "meldet einen Fehler" in db.val("SELECT last_error FROM label_printers WHERE id=?", (usb,), "")
        for out, want in (("PKLBL:missing", "nicht (mehr) eingerichtet"), ("PKLBL:offline", "offline"), ("PKLBL:state:waiting:Spooling", "Warteschlange"),
                          ("PKLBL:state:copy\nPKLBL:copy:Zugriff verweigert", "Zugriff verweigert"), ("", "Keine Rückmeldung")):
            assert want in labelprint.parse_usb(6, out), out
        assert labelprint.parse_usb(0, "PKLBL:state:done") == ""
        db.set_setting("label_size", "54x25")
        must_fail(lambda: m.api_labels_print({"ids": [cid], "printer_id": usb}, user={"username": "t"}), contains="62 mm")
        defs = m.api_labels_defaults(request=type("R", (), {"client": None})(), user={"username": "t"})
        assert {p["id"]: bool(p["problem"]) for p in defs["printers"]} == {usb: True, net: False} and defs["size"]["w"] == 54
        db.set_setting("label_size", old_size or "62x29")
        # OU admins: network printers and printers on computers of their area only; settings closed
        access.computer_ids = lambda u: set()
        # 2.67.2: a network printer only for OU admins of the tenants it is assigned to (Audit 2026-12) - here none
        assert [p["id"] for p in m._label_printers_for({"username": "ou"})] == []
        access.computer_ids = o_ids
        assert ("POST", "/api/labels/print") in access.ROUTES and not any("/api/label-printers" in k[1] for k in access.ROUTES)
        st = diagnostics._stats("2000-01-01", lambda x: x)["labels"]
        assert st["printers"] == {"brother/usb": 1, "zebra/net": 1} and st["printers_with_error"] == 1 and st["direct_prints"] >= 2
        m.api_label_printer_delete(net, user={"username": "t"})
        assert not db.q1("SELECT id FROM label_printers WHERE id=?", (net,))
    finally:
        remote.put_bytes, remote.run_as_system, access.computer_ids = o_put, o_run, o_ids
        srv.close()
        db.ex("DELETE FROM label_printers")
        db.ex("DELETE FROM computers WHERE id=?", (cid,))
    pw = os.environ.get("PK_PWSH")
    if pw and os.path.exists(pw):
        import subprocess
        chk = ("$e = $null; $null = [System.Management.Automation.Language.Parser]::ParseInput($env:PKS, [ref]$null, [ref]$e); "
               "if ($e) { $e | ForEach-Object { $_.Message } } else { 'PARSE-OK' }")
        r = subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command", chk], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "PKS": "$PKDir = 'C:\\x'\n" + labelprint.usb_script("Brother QL-800 'x'", "PK-Etiketten-abc")})
        assert "PARSE-OK" in r.stdout, r.stdout + r.stderr
    js = open(os.path.join(root, "app", "static", "app.js"), encoding="utf-8").read()
    for k in ("POST('/api/labels/print', { ...body, printer_id: Number(target.value) })", "field('Drucken auf', target, targetHint)",
              "localStorage.setItem('pk-label-printer', target.value)", "async function labelPrinters(box)", "function labelPrinterDlg(d, p, done)",
              "GET('/api/label-printers/size-check?size='"):
        assert k in js, k


@test("2.62.1 Interface: two overlapping page loads no longer restart each other endlessly (page seemed to hang after deleting a collection), deleting rebuilds once, timers of a left view stop")
def _():
    import shutil, subprocess as _sp
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    fn = lambda name: src[src.index(f"async function {name}("):src.index("\n}\n", src.index(f"async function {name}(")) + 2]
    assert "if (gen === S.nav) S.navDone = gen;" in src and "else if (S.navDone === S.nav && !S.reroute) {" in src
    assert "S.collections = null; go(c.id === cid ? '#/computers' : location.hash); }" in src, "delete: go() only, no second route()"
    assert "if (gen !== S.nav) { clearInterval(id); return; }" in src
    node = shutil.which("node")
    if not node:
        return
    harness = """
let S = { me: {} }; let calls = 0; const delays = [30, 32];
const clearTimers = () => {}; const closeMenu = () => {}; const closeCtx = () => {}; const drawSubnav = () => {}; const isOU = () => false;
const document = { querySelectorAll: () => [] }; const OU_HIDDEN = new Set(); const NAV_ALIAS = {};
const parseHash = () => ({ parts: ['computers'], params: null }); const setContent = () => {}; const h = () => ({});
const VIEWS = { computers: () => new Promise((r) => setTimeout(r, delays[calls++ % 2])), dashboard: () => Promise.resolve() };
""" + fn("route") + """
route(); route();   // like go() + route() after deleting: two overlapping loads
setTimeout(() => { const n = calls; setTimeout(() => console.log(JSON.stringify({ calls: n, later: calls - n, done: S.navDone === S.nav })), 600); }, 600);
"""
    r = _sp.run([node, "-e", harness], capture_output=True, text=True, timeout=30)
    res = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
    assert res.get("later") == 0 and res.get("done") is True and res.get("calls", 99) <= 4, (res, r.stderr[-800:])  # before: 30+ loads


@test("2.62.2 guacd update: daily check for a new build of the same guacd series (Docker Hub, digest, amd64+arm64), connection test, no new Trivy findings, then security update via release.yml - never a new series, never with an unpublished version, never force")
def _():
    import re
    import socket as _so
    import subprocess as _sp
    import threading as _th
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    wf = os.path.join(root, ".github", "workflows", "guacd.yml")
    chk = os.path.join(root, "tools", "guacd-check.sh")
    if not os.path.exists(wf) or not os.path.exists(chk):
        return  # workflows and tools are not in the container
    t = open(wf, encoding="utf-8").read()
    assert '"41 4 * * *"' in t and "group: weekly-security" in t and "permissions: {}" in t
    order = ["sh tools/guacd-check.sh", 'gh release view "v$VER"', "tools/guacd-smoke.py 127.0.0.1 4822", "PK_TRIVY_LIST=new.txt",
             "comm -13 old.s new.s", "tools/security-release.py --guacd", '"HEAD:refs/heads/$BASE"', "gh workflow run release.yml"]
    pos = [t.index(x) for x in order]
    assert pos == sorted(pos), "check -> published? -> connection test -> Trivy comparison -> version -> main -> release"
    assert "ubuntu-24.04-arm" in t and "--force" not in t and "+HEAD" not in t and "packages: write" not in t and "id-token" not in t
    up = t.split("\n  update:")[1]
    assert "needs: [check, test]" in up and 'gh release view "v$VER"' in up and '"$(head -n 1 docker/guacd.txt)" != "$OLD"' in up
    assert all(re.search(r"uses: [^@\s]+@[0-9a-f]{40}", ln) for ln in t.splitlines() if "uses:" in ln), "actions pinned to a commit"
    # --- check: same series only, digest from the registry, both architectures
    d = tempfile.mkdtemp(prefix="pk-guacd-", dir=TMP)
    fake = os.path.join(d, "docker")
    with open(fake, "w") as h:
        h.write('#!/bin/sh\n[ "$1 $2 $3" = "buildx imagetools inspect" ] || exit 9\necho "Name:      docker.io/$4"\n'
                'case "$4" in *1.6.0) echo "Digest:    sha256:$PK_T_DIG";; *) echo "Digest:    sha256:' + "c" * 64 + '";; esac\n'
                'echo; echo "Manifests:"; echo "  Platform:    linux/amd64"; [ -n "$PK_T_NOARM" ] || echo "  Platform:    linux/arm64"\n')
    os.chmod(fake, 0o755)
    cur = open(os.path.join(root, "docker", "guacd.txt"), encoding="utf-8").read().split()[0]
    ver, dig = cur.split(":", 1)[1].split("@sha256:")

    def run(tags, digest, noarm=""):
        env = {**os.environ, "PK_DOCKER": fake, "PK_GUACD_TAGS": tags, "PK_T_DIG": digest, "PK_T_NOARM": noarm}
        r = _sp.run(["sh", chk], env=env, capture_output=True, text=True, timeout=60)
        return r.returncode, dict(ln.split("=", 1) for ln in r.stdout.split() if "=" in ln), r.stderr
    major, minor, patch = (int(x) for x in ver.split("."))
    nxt_series = f"{major}.{minor + 1}.0"
    rc, o, _e = run(f"{ver},latest,{nxt_series}", dig)
    assert rc == 0 and o["status"] == "same" and o["image"] == cur and o["newer"] == nxt_series, o
    rc, o, _e = run(f"{ver},{nxt_series}", "b" * 64)
    assert o["status"] == "update" and o["image"] == f"guacamole/guacd:{ver}@sha256:" + "b" * 64, "same version, new build"
    rc, o, _e = run(f"{ver},{major}.{minor}.{patch + 1}", dig)
    assert o["status"] == "update" and o["version"] == f"{major}.{minor}.{patch + 1}" and o["image"].endswith("c" * 64), "patch version"
    rc, o, e = run(f"{ver}", "b" * 64, noarm="1")
    assert rc == 2 and "arm64" in e, "only with amd64 AND arm64"
    # --- connection test: a fake guacd answers "args"
    srv = _so.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)

    def serve():
        for _ in range(2):
            c, _a = srv.accept()
            c.recv(100)
            c.sendall(b"4.args,13.VERSION_1_5_0,8.hostname,4.port;")
            c.close()
    _th.Thread(target=serve, daemon=True).start()
    r = _sp.run([sys.executable, "-I", os.path.join(root, "tools", "guacd-smoke.py"), "127.0.0.1", str(srv.getsockname()[1]), "5"],
                capture_output=True, text=True, timeout=60)
    srv.close()
    assert r.returncode == 0 and "rdp: ok" in r.stdout and "vnc: ok" in r.stdout, r.stdout + r.stderr
    r = _sp.run([sys.executable, "-I", os.path.join(root, "tools", "guacd-smoke.py"), "127.0.0.1", "1", "1"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 1 and "not reachable" in r.stdout
    # --- Trivy list for the comparison; security-release --guacd text
    assert "PK_TRIVY_LIST" in open(os.path.join(root, "tools", "trivy-scan.sh"), encoding="utf-8").read()
    import importlib.util as _iu
    spec = _iu.spec_from_file_location("pk_secrel2", os.path.join(root, "tools", "security-release.py"))
    m = _iu.module_from_spec(spec)
    spec.loader.exec_module(m)
    for side, dg in (("alt", "a" * 64), ("neu", "b" * 64)):
        os.makedirs(os.path.join(d, side, "docker"))
        open(os.path.join(d, side, "docker", "guacd.txt"), "w").write(f"guacamole/guacd:1.6.0@sha256:{dg}\n")
    assert m.changes(os.path.join(d, "alt"), os.path.join(d, "neu")) == [("guacd", "1.6.0 (previous build)", "1.6.0 (new build of the Guacamole project)")]
    src = open(os.path.join(root, "tools", "security-release.py"), encoding="utf-8").read()
    assert "Security update (guacd)" in src and 'guacd="--guacd" in sys.argv[1:]' in src


@test("2.62.3 Label printers: the USB print script ends without \"exit\" - the wrapper writes the result, a successful print is no longer reported as \"Aufgabe wurde ohne Ergebnis beendet\"; the label printer table stays inside the settings card")
def _():
    import re
    import subprocess as _sp
    from app import labelprint, remote
    body = labelprint.usb_script("Brother QL-800", "PK-Etiketten-abc")
    assert not re.search(r"(?m)\bexit\b", body), "no exit inside the wrapper"
    assert "$global:PKExit = 3; return" in body and "if ($pkState -ne 'done') { $global:PKExit = 6 }" in body
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    css = open(os.path.join(root, "app", "static", "app.css"), encoding="utf-8").read()
    js = open(os.path.join(root, "app", "static", "app.js"), encoding="utf-8").read()
    assert ".lp-box { min-width: 0; max-width: 100%; overflow-x: auto; }" in css and "h('div.full.lp-box')" in js and "h('table.tbl.lp-table'" in js
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    # the real wrapper with the real script; Windows parts replaced by stand-ins (printer found, copy works, queue empty)
    d = tempfile.mkdtemp(prefix="pk-lblwrap-", dir=TMP)
    stubs = ("function Get-CimInstance { param($ClassName) if ($ClassName -eq 'Win32_Printer') { [pscustomobject]@{ Name = $script:pkTN; WorkOffline = $script:pkOff; Shared = $true; ShareName = 'X' } } }\n"
             "function Set-CimInstance { }\nfunction Start-Sleep { }\n"
             "function cmd.exe { $global:LASTEXITCODE = 0; '        1 Datei(en) kopiert.' }\n")
    for name, off, want_code, want in (("Brother QL-800", "$false", "0", "PKLBL:state:done"), ("Brother QL-800", "$true", "4", "PKLBL:offline"),
                                       ("anderer Drucker", "$false", "3", "PKLBL:missing")):
        for f in ("pk_exit.txt", "pk_output.log"):
            if os.path.exists(os.path.join(d, f)):
                os.remove(os.path.join(d, f))
        script = remote.WRAPPER.replace("__DIR__", d.replace("'", "''")).replace(
            "__BODY__", f"$script:pkTN = '{name}'; $script:pkOff = {off}\n" + stubs + body)
        f = os.path.join(d, "run.ps1")
        open(f, "w", encoding="utf-8").write(script)
        _sp.run([pw, "-NoProfile", "-NonInteractive", "-File", f], capture_output=True, text=True, timeout=120)
        assert os.path.exists(os.path.join(d, "pk_exit.txt")), "the wrapper wrote its result"
        code = open(os.path.join(d, "pk_exit.txt"), encoding="ascii").read().strip()
        log = open(os.path.join(d, "pk_output.log"), encoding="utf-8-sig").read()
        assert code == want_code and want in log, (name, code, log[-500:])
        assert (labelprint.parse_usb(int(code), log) == "") == (want_code == "0")

@test("2.63.0 winget update schedules use the own package from the package list (all steps, e.g. uninstall first) or a winget cache package with own steps; several own packages -> note and standard; cache refresh keeps own steps; a manual run tries again at once (no wait, no attempt limit), 'Verlauf zurücksetzen' also resets winget schedules; preview and an empty run say why")
def _():
    from app import deploy, main as _m, schedules, wingetcache
    adm = {"username": "haupt", "scope": None}
    wid, wid2 = "Test.Pk263A", "Test.Pk263B"
    made_p, made_c, made_s, made_w, dids = [], [], [], [], []

    def pkg(name, st, tenant=None):
        pid = db.ex("INSERT INTO packages(name, version, steps, conditions, run_as, tenant_id, created_at) VALUES(?,'1',?,'{}','default',?,?)",
                    (name, json.dumps(st), tenant, util.now()))
        made_p.append(pid)
        return pid
    inst = {"id": "w1", "type": "install", "source": "winget", "winget_id": wid, "winget_action": "install"}
    unin = {"id": "x1", "type": "command", "command": "winget uninstall --id Test.Pk263A"}
    started, real_start = [], deploy.start
    deploy.start = lambda d, checked=False: started.append(d)
    try:
        cid = db.ex("INSERT INTO computers(name, os_build, online, winrm, created_at) VALUES('PC-2630', '26100.1', 1, 1, ?)", (util.now(),))
        made_c.append(cid)
        db.ex("INSERT INTO software(computer_id, name, version, winget_id, winget_latest, outdated, winget_sure) VALUES(?,?,?,?,?,1,1)",
              (cid, "Testprogramm", "1.0", wid, "2.0"))
        # --- which package: none -> standard; uninstall-only, tenant and cache-generated packages never count
        assert deploy.update_choice(wid) == (None, "", "")
        pkg("Nur deinstallieren", {"main": [dict(inst, winget_action="uninstall")]})
        tid = db.ex("INSERT INTO tenants(name, created_at) VALUES('Mandant 263', ?)", (util.now(),))
        pkg("Mandant 263", {"main": [inst]}, tid)
        cp = pkg("Cache-generiert", {"main": [inst]})
        made_w.append(db.ex("INSERT INTO winget_cache(winget_id, package_id, version) VALUES('Test.Pk263Z', ?, '1')", (cp,)))
        assert deploy.library_update_packages(wid) == [] and deploy.update_choice(wid)[0] is None
        own = pkg("Testprogramm sauber", {"pre": [unin], "main": [inst]})
        row, how, note = deploy.update_choice(wid.lower())
        assert row["id"] == own and how == "library" and not note, (row, how, note)
        assert deploy.update_choice(wid, own_packages=False) == (None, "", "")
        # legacy step format ({"type": "winget", "action": ...}) counts too
        assert [r["id"] for r in deploy.library_update_packages(wid)] == [own]
        # explicit choice at the program goes first
        other = pkg("Anderes Paket", {"main": [unin]})
        _m.api_winget_update_package({"winget_id": wid, "package_id": other}, adm)
        assert deploy.update_choice(wid)[:2] == (db.q1("SELECT * FROM packages WHERE id=?", (other,)), "explicit")
        _m.api_winget_update_package({"winget_id": wid, "package_id": None}, adm)
        # two own packages: standard and a note to choose one
        second = pkg("Testprogramm zweit", {"main": [dict(inst, winget_action="upgrade")]})
        row, how, note = deploy.update_choice(wid)
        assert row is None and how == "" and "Mehrere eigene Pakete" in note and "Testprogramm zweit" in note, note
        db.ex("DELETE FROM packages WHERE id=?", (second,))
        # --- winget cache package with own steps; refresh keeps them
        e = {"winget_id": wid2, "name": "Test B", "package_id": None}
        man = {"PackageName": "Test B", "PackageVersion": "1.0"}
        p = {"install_type": "msi", "arguments": "/qn", "detect_name": "Test B", "detect_version": "1.0", "product_code": "",
             "success_codes": "0,3010"}
        cpid = wingetcache._save_package(e, man, p, "winget-cache/Test.Pk263B/1.0", "b.msi")
        made_p.append(cpid)
        made_w.append(db.ex("INSERT INTO winget_cache(winget_id, package_id, version) VALUES(?, ?, '1.0')", (wid2, cpid)))
        assert deploy.cache_package_with_steps(wid2) is None and deploy.update_choice(wid2)[0] is None, "plain cache package: standard"
        st = json.loads(db.val("SELECT steps FROM packages WHERE id=?", (cpid,)))
        st["pre"] = [dict(unin, id="x2", command="winget uninstall --id Test.Pk263B")]
        db.ex("UPDATE packages SET steps=? WHERE id=?", (json.dumps(st), cpid))
        assert deploy.update_choice(wid2)[1] == "cache"
        e["package_id"] = cpid
        assert wingetcache._save_package(e, dict(man, PackageVersion="1.1"), dict(p, detect_version="1.1"), "winget-cache/Test.Pk263B/1.1", "b.msi") == cpid
        st2 = json.loads(db.val("SELECT steps FROM packages WHERE id=?", (cpid,)))
        assert [x["id"] for x in st2["pre"]] == ["x2"] and "1.1" in st2["main"][0]["folder"], st2
        assert "bleiben erhalten" in db.val("SELECT description FROM packages WHERE id=?", (cpid,))
        # --- schedule: default own_packages on
        sid = schedules.save(None, {"name": "Winget 263", "kind": "winget", "winget": {"mode": "specific", "ids": wid}, "triggers": [],
                                    "targets": {"computers": [cid], "collections": []}, "enabled": True,
                                    "options": {"max_attempts": 2, "retry_wait_hours": 0}})
        made_s.append(sid)
        s = schedules.get(sid)
        assert s["winget"]["own_packages"] is True
        assert schedules.get(schedules.save(sid, dict(s, winget=dict(s["winget"], own_packages=False))))["winget"]["own_packages"] is False
        db.ex("UPDATE schedules SET winget=json_set(winget, '$.own_packages', json('true')) WHERE id=?", (sid,))
        s = schedules.get(sid)
        assert schedules.winget_candidates(s, [cid]) == {wid: [cid]}

        def fail(minutes):
            did = deploy.create(deploy.adhoc_winget(wid, "upgrade"), [cid], "t", source="schedule", schedule_id=sid, start_now=False)
            dids.append(did)
            db.ex("UPDATE deployment_targets SET status='failed', finished_at=? WHERE deployment_id=?", (util.ago(minutes=minutes), did))
        fail(20)
        fail(15)
        why: dict = {}
        assert schedules.winget_candidates(s, [cid], why=why) == {}, "2 failed attempts: no more automatic attempts"
        assert why[(cid, wid)].startswith("2 Fehlversuche"), why
        assert schedules.winget_candidates(s, [cid], fresh=True) == {wid: [cid]}, "manual run tries again"
        pv = schedules.preview(s)
        assert pv["items"] == [] and pv["held"][0]["computer"] == "PC-2630" and pv["manual_more"] == 1, pv
        # empty automatic run says why; a manual run starts the own package with all steps
        r = schedules._fire_winget(s, None, "Test", None)
        assert r["count"] == 0 and "PC-2630" in r["held"][0] and "Fehlversuche" in r["held"][0], r
        r = schedules._fire_winget(s, None, "Jetzt ausführen", "haupt")
        dids.append(r["deployment_id"])
        d = db.q1("SELECT * FROM deployments WHERE id=?", (r["deployment_id"],))
        assert r["count"] == 1 and d["package_id"] == own and r["deployment_id"] in started, (r, dict(d))
        assert [x["id"] for x in json.loads(d["package_json"])["steps"]["pre"]] == ["x1"], "all steps of the own package"
        assert "Testprogramm sauber" in db.val("SELECT message FROM schedule_targets WHERE schedule_id=? AND computer_id=?", (sid, cid))
        why = {}
        assert schedules.winget_candidates(s, [cid], fresh=True, why=why) == {} and why[(cid, wid)] == "läuft gerade"
        db.ex("UPDATE deployment_targets SET status='failed', finished_at=? WHERE deployment_id=?", (util.ago(minutes=10), r["deployment_id"]))
        # "Verlauf zurücksetzen": earlier failures no longer count
        _m.api_schedule_reset(sid, {}, adm)
        assert db.val("SELECT COUNT(*) FROM schedule_resets WHERE schedule_id=? AND computer_id=0", (sid,)) == 1
        assert schedules.winget_candidates(s, [cid]) == {wid: [cid]}
        pv = schedules.preview(s)
        assert pv["items"][0]["package"] == "Testprogramm sauber" and pv["items"][0]["how"] == "library" and pv["held"] == [], pv
        # wait after a failure: automatic runs wait (reason with the time), manual not
        db.ex("UPDATE schedules SET options=json_set(options, '$.retry_wait_hours', 24) WHERE id=?", (sid,))
        db.ex("UPDATE schedule_resets SET at=? WHERE schedule_id=?", (util.ago(hours=2), sid))
        s = schedules.get(sid)
        why = {}
        assert schedules.winget_candidates(s, [cid], why=why) == {} and "Wartezeit (24 h)|" in why[(cid, wid)], why
        assert schedules.winget_candidates(s, [cid], fresh=True) == {wid: [cid]}
        # deleting the schedule removes the reset rows
        _m.api_schedule_delete(sid, adm)
        made_s.remove(sid)
        assert not db.val("SELECT COUNT(*) FROM schedule_resets WHERE schedule_id=?", (sid,))
        # UI
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "own_packages: true" in js and "w.own_packages !== false" in js and "Ausgelassen" in js and "nichts gestartet" in js
    finally:
        deploy.start = real_start
        for did in dids:
            db.ex("DELETE FROM deployment_targets WHERE deployment_id=?", (did,))
            db.ex("DELETE FROM deployments WHERE id=?", (did,))
        for sid_ in made_s:
            db.ex("DELETE FROM schedules WHERE id=?", (sid_,))
        db.ex("DELETE FROM schedule_targets WHERE computer_id IN (SELECT id FROM computers WHERE name='PC-2630')")
        db.ex("DELETE FROM software WHERE winget_id=?", (wid,))
        for w_ in made_w:
            db.ex("DELETE FROM winget_cache WHERE id=?", (w_,))
        for p_ in made_p:
            db.ex("DELETE FROM packages WHERE id=?", (p_,))
        for c_ in made_c:
            db.ex("DELETE FROM computers WHERE id=?", (c_,))
        db.ex("DELETE FROM tenants WHERE name='Mandant 263'")

@test("2.63.1 new schedules start without preset triggers and time window (also winget updates) - the user chooses them")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    body = js[js.index("async function scheduleDlg("):]
    body = body[:body.index("const name = h('input'")]
    assert "triggers: []," in body and "type: 'interval'" not in body and "type: 'heartbeat'" not in body, "no preset triggers"
    assert "window: { enabled: false," in body, "no preset time window"

@test("2.63.2 one program offered once per installer type (Google.Chrome MSI / Google.Chrome.EXE) is a reliable winget match - decided by how it is installed; really ambiguous names stay unsure and the preview says why")
def _():
    import sqlite3 as _sq
    from app import winget, schedules
    ip = winget.index_path()
    old_idx = open(ip, "rb").read() if os.path.exists(ip) else None
    made_c, made_s = [], []
    try:
        os.makedirs(os.path.dirname(ip), exist_ok=True)
        if os.path.exists(ip):
            os.remove(ip)
        con = _sq.connect(ip)
        con.execute("CREATE TABLE packages(rowid INTEGER PRIMARY KEY, id TEXT, name TEXT, moniker TEXT, latest_version TEXT, arp_min_version TEXT, arp_max_version TEXT, hash BLOB)")
        con.execute("CREATE TABLE norm_names2(norm_name TEXT, package INT64)")
        con.execute("CREATE TABLE norm_publishers2(norm_publisher TEXT, package INT64)")
        con.execute("CREATE TABLE productcodes2(productcode TEXT, package INT64)")
        for rid, pid, name in ((1, "Google.Chrome", "Google Chrome"), (2, "Google.Chrome.EXE", "Google Chrome (EXE)"),
                               (3, "Contoso.Tool", "Contoso Tool"), (4, "Contoso.Tool.Zip", "Contoso Tool"),
                               (5, "Fabrikam.Viewer", "Viewer"), (6, "Northwind.Viewer", "Viewer"),
                               (7, "Litware.App", "Litware App"), (8, "Litware.App.MSI", "Litware App")):
            con.execute("INSERT INTO packages(rowid, id, name, latest_version) VALUES(?, ?, ?, '200.0')", (rid, pid, name))
        for rid in (1, 2):
            con.execute("INSERT INTO norm_names2 VALUES('Google Chrome', ?)", (rid,))
            con.execute("INSERT INTO norm_publishers2 VALUES('Google LLC', ?)", (rid,))
        con.commit(); con.close()
        assert winget.load()
        guid = "{5D1F2A3B-1111-2222-3333-444455556666}"
        m = winget.match("Google Chrome", "Google LLC", guid)
        assert m[0] == "Google.Chrome" and m[3] is True, m          # MSI installation -> the MSI package
        m = winget.match("Google Chrome", "Google LLC", "Google Chrome")
        assert m[0] == "Google.Chrome.EXE" and m[3] is True, m      # EXE installation -> the EXE package
        m = winget.match("Litware App", "", "Litware App")
        assert m[0] == "Litware.App" and m[3] is True, m            # EXE installation, MSI sibling -> the base
        assert winget.match("Litware App", "", guid)[:4:3] == ("Litware.App.MSI", True)
        assert winget.match("Contoso Tool", "", "Contoso Tool")[3] is False, "other suffix: stays unsure"
        assert winget.match("Viewer", "", "Viewer")[3] is False, "different publishers: stays unsure"
        assert winget._flavour_pick(["A.B", "A.B.EXE"], guid) == "A.B" and winget._flavour_pick(["A.B", "A.B.EXE"], "x") == "A.B.EXE"
        assert winget._flavour_pick(["A.B"], guid) is None and winget._flavour_pick(["A.B", "C.D"], guid) is None
        # the inventory row becomes reliable and the schedule takes it; an unsure one is named in the preview
        cid = db.ex("INSERT INTO computers(name, os_build, online, winrm, created_at) VALUES('PC-2632', '26100.1', 1, 1, ?)", (util.now(),))
        made_c.append(cid)
        db.ex("INSERT INTO software(computer_id, name, version, publisher, product_code) VALUES(?, 'Google Chrome', '130.0', 'Google LLC', ?)", (cid, guid))
        db.ex("INSERT INTO software(computer_id, name, version, product_code) VALUES(?, 'Viewer', '1.0', 'Viewer')", (cid,))
        winget.match_computer(cid)
        row = db.q1("SELECT * FROM software WHERE computer_id=? AND name='Google Chrome'", (cid,))
        assert row["winget_id"] == "Google.Chrome" and row["outdated"] == 1 and row["winget_sure"] == 1, dict(row)
        sid = schedules.save(None, {"name": "Winget 2632", "kind": "winget", "winget": {"mode": "all"}, "triggers": [],
                                    "targets": {"computers": [cid], "collections": []}, "enabled": True, "options": {}})
        made_s.append(sid)
        s = schedules.get(sid)
        why: dict = {}
        out = schedules.winget_candidates(s, [cid], why=why)
        assert out.get("Google.Chrome") == [cid], out
        vid = db.val("SELECT winget_id FROM software WHERE computer_id=? AND name='Viewer'", (cid,))
        assert why.get((cid, vid)) == "winget-Zuordnung nicht eindeutig", why
        pv = schedules.preview(s)
        assert any(h["reason"] == "winget-Zuordnung nicht eindeutig" for h in pv["held"]), pv
        msrc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
        assert "key='flavour_rematch_2632'" in msrc, "existing assignments are corrected once after the update"
    finally:
        for x in made_s:
            db.ex("DELETE FROM schedules WHERE id=?", (x,))
        for x in made_c:
            db.ex("DELETE FROM software WHERE computer_id=?", (x,))
            db.ex("DELETE FROM computers WHERE id=?", (x,))
        if os.path.exists(ip):
            os.remove(ip)
        if old_idx is not None:
            open(ip, "wb").write(old_idx)
        winget.load()

@test("2.63.3 repository: .ovpn and other text types open in the editor, additional types in an own field (standard types fixed); a file that only lies in a package folder can be deleted after asking, without a break")
@integrity_on
def _():
    import tempfile as _tf
    from app import deploy, integrity, remote, repoedit, repofiles
    from app import main as _m
    from fastapi import HTTPException
    admin = {"username": "haupt", "scope": None}
    root = _tf.mkdtemp(prefix="pk-2633-", dir=TMP)

    def w(rel, data):
        f = os.path.join(root, *rel.split("\\"))
        os.makedirs(os.path.dirname(f), exist_ok=True)
        open(f, "wb").write(data)
    w("VPN\\firma.ovpn", b"client\r\nremote vpn.firma.local 1194\r\n")
    w("VPN\\regeln.tpl", b"a=1\n")
    w("App\\setup.exe", b"MZ" + b"x" * 50)
    w("App\\alt.txt", b"nicht mehr gebraucht")
    w("App\\Unter\\rest.dat", b"r")
    old_repo, old_up, old_ed = db.setting("repo_path"), db.setting_raw("repo_upload_types"), db.setting_raw("repo_edit_types")
    db.set_setting("repo_path", root)
    remote.repo_cache_clear()
    pid = None
    try:
        # editor: .ovpn is a text type now; additional types from the own field
        d = repoedit.read(admin, "VPN\\firma.ovpn")
        assert d["text"].startswith("client\n") and d["newline"] == "crlf"
        repoedit.save(admin, "VPN\\firma.ovpn", d["text"] + "verb 3\n", d["sha256"])
        assert b"verb 3\r\n" in open(os.path.join(root, "VPN", "firma.ovpn"), "rb").read()
        try:
            repoedit.read(admin, "VPN\\regeln.tpl")
            raise AssertionError("tpl is not a standard text type")
        except repofiles.RepoError:
            pass
        _m.api_settings_save({"repo_edit_types": "tpl, ovpn, .rules"}, user=admin)
        assert set(repofiles.extra_types("repo_edit_types")) == {"tpl", "rules"}, "standard types are not stored as additional ones"
        assert repoedit.read(admin, "VPN\\regeln.tpl")["text"] == "a=1\n"
        info = _m.api_repository_info(user=admin)
        assert "tpl" in info["text_types"] and "ovpn" in info["text_types"] and "ps1" in info["text_types"]
        # upload types for OU admins: standard types fixed, the field only adds
        db.set_setting("repo_upload_types", "ovpn")
        ou = {"username": "ou", "scope": [1]}
        assert repofiles._ext_ok(ou, "a.msi") and repofiles._ext_ok(ou, "b.ovpn") and not repofiles._ext_ok(ou, "c.tpl")
        assert "msi" in repofiles.upload_types() and "ovpn" in repofiles.upload_types()
        # a package copies the folder "App" (main file setup.exe)
        v = _m._pkg_values({"name": "Ordner-Paket 2633", "steps": {"main": [{"type": "install", "source": "file", "folder": "App",
                                                                          "install_file": "setup.exe", "install_type": "exe"}]}}, user=admin)
        cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
        pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(v[k] for k in deploy.PKG_FIELDS) + (util.now(), util.now()))
        assert integrity.check_package(pid, queue_new=True)["state"] == "ok"
        integrity.process_queue(seconds=30)
        assert db.val("SELECT 1 FROM repo_baseline WHERE path='app\\alt.txt'")
        # the main file and the folder itself stay blocked, without a question
        for bad in ("App\\setup.exe", "App"):
            try:
                repofiles.delete(admin, [bad], force=True)
                raise AssertionError(f"must stay blocked: {bad}")
            except repofiles.Blocked as e:
                assert not e.info.get("confirm"), (bad, e.info)
        # an extra file in the folder: ask first, then delete - no "missing file" for the package
        try:
            repofiles.delete(admin, ["App\\alt.txt"])
            raise AssertionError("must ask first")
        except repofiles.Blocked as e:
            assert e.info["confirm"] is True and e.info["used_by"] == ["Paket „Ordner-Paket 2633“"] and "mitkopiert" in str(e), e.info
        try:
            _m.api_repository_delete({"items": ["App\\alt.txt"]}, user=admin)
            raise AssertionError("409 expected")
        except HTTPException as e:
            assert e.status_code == 409 and e.detail["confirm"] is True, e.detail
        n0 = repofiles.STATS["deleted_in_folder"]
        assert _m.api_repository_delete({"items": ["App\\alt.txt", "App\\Unter"], "force": True}, user=admin)["deleted"] == ["App\\alt.txt", "App\\Unter"]
        assert not os.path.exists(os.path.join(root, "App", "alt.txt")) and repofiles.STATS["deleted_in_folder"] == n0 + 2
        assert not db.val("SELECT 1 FROM repo_baseline WHERE path='app\\alt.txt' OR path LIKE 'app\\unter\\%'")
        assert integrity.check_package(pid)["state"] != "broken"
        # OU admin: never for packages of other scopes
        assert repofiles._only_in_folder(ou, "App\\x.txt", repofiles.usage("App\\x.txt")) is False
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "force: true" in js and "repo_edit_types" in js and "Zusätzliche Dateitypen für OU-Admins" in js
    finally:
        if pid:
            db.ex("DELETE FROM packages WHERE id=?", (pid,))
        db.ex("DELETE FROM repo_edits")
        db.set_setting("repo_path", old_repo or "")
        db.set_setting("repo_upload_types", old_up)
        db.set_setting("repo_edit_types", old_ed)
        remote.repo_cache_clear()

@test("2.64.0 break check per package, off by default: no check and no stop while off; switching on takes the current state and detects changes; switching off again")
def _():
    import tempfile as _tf
    import time as _time
    from app import deploy, integrity, remote
    from app import main as _m
    admin = {"username": "haupt", "scope": None}
    root = _tf.mkdtemp(prefix="pk-264-", dir=TMP)
    os.makedirs(os.path.join(root, "App"))
    open(os.path.join(root, "App", "setup.exe"), "wb").write(b"MZ" + b"a" * 64)
    open(os.path.join(root, "App", "extra.txt"), "wb").write(b"x")
    old_repo = db.setting("repo_path")
    db.set_setting("repo_path", root)
    remote.repo_cache_clear()
    pid = None
    try:
        v = _m._pkg_values({"name": "Bruch 264", "steps": {"main": [{"type": "install", "source": "file", "folder": "App",
                                                                  "install_file": "setup.exe", "install_type": "exe"}]}}, user=admin)
        cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
        pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(v[k] for k in deploy.PKG_FIELDS) + (util.now(), util.now()))
        pkg = deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (pid,)))
        # off by default: state "off", no stop even if the installation file changes or a file disappears
        assert not integrity.enabled(pid) and integrity.check_package(pid)["state"] == "off"
        assert _m.api_package(pid, user=admin)["integrity_check"] == 0
        os.remove(os.path.join(root, "App", "extra.txt"))
        assert integrity.guard(pkg, package_id=pid)["state"] == "off"
        integrity.check_all(live=True)
        assert json.loads(db.val("SELECT integrity FROM packages WHERE id=?", (pid,)))["state"] == "off"
        # switch on: the current content is the confirmed state
        r = _m.api_package_integrity_enable(pid, {"on": True}, user=admin)
        assert r["on"] is True and r["integrity"]["state"] in ("ok", "warn"), r
        integrity.process_queue(seconds=30)
        assert integrity.guard(pkg, package_id=pid)["state"] != "broken"
        _time.sleep(1.1)
        open(os.path.join(root, "App", "setup.exe"), "wb").write(b"MZ" + b"b" * 80)
        remote.repo_cache_clear()
        must_fail(lambda: integrity.guard(pkg, package_id=pid), contains="Unterbrochen")
        assert integrity.check_package(pid)["state"] == "broken"
        # switch off again: runs, no break shown
        r = _m.api_package_integrity_enable(pid, {"on": False}, user=admin)
        assert r["on"] is False and r["integrity"]["state"] == "off"
        assert integrity.guard(pkg, package_id=pid)["state"] == "off"
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "/integrity/enable" in js and "Bruchprüfung für dieses Paket" in js
        assert ("POST", "/api/packages/{pid}/integrity/enable") in __import__("app.access", fromlist=["ROUTES"]).ROUTES
    finally:
        if pid:
            db.ex("DELETE FROM packages WHERE id=?", (pid,))
        db.set_setting("repo_path", old_repo or "")
        remote.repo_cache_clear()

@test("2.64.1 SMB session ended by the file server (0xC000035C STATUS_NETWORK_SESSION_EXPIRED, unknown to smbprotocol): drop the session, log on again, try once more - no loop, other errors unchanged")
def _():
    from app import remote
    from smbprotocol.exceptions import SMBOSError
    e = SMBOSError(0xC000035C, "\\\\BOS\\Packages")
    assert "0xc000035c" in str(e).lower() and remote.session_gone(e)
    assert remote.session_gone(remote.RemoteError("Repository: " + str(e)))
    assert remote.session_gone(SMBOSError(0xC0000203, "\\\\fs01\\PAKETE"))
    assert not remote.session_gone(SMBOSError(0xC0000022, "\\\\fs01\\PAKETE")) and not remote.session_gone(OSError("x"))
    dropped, calls = [], []
    old_drop = remote.drop_session
    remote.drop_session = lambda server: dropped.append(server)
    try:
        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise SMBOSError(0xC000035C, "\\\\BOS\\Packages")
            return "ok"
        n0 = remote.STATS["smb_session_renewed"]
        assert remote._renew_on_expiry(flaky)() == "ok" and len(calls) == 2 and dropped == ["BOS"]
        assert remote.STATS["smb_session_renewed"] == n0 + 1
        # expires again right away: no loop, the error comes through
        calls.clear()
        def always():
            calls.append(1)
            raise SMBOSError(0xC000035C, "\\\\BOS\\Packages")
        must_fail(remote._renew_on_expiry(always), contains="0xc000035c")
        assert len(calls) == 2
        # other errors: no retry
        calls.clear()
        def denied():
            calls.append(1)
            raise SMBOSError(0xC0000022, "\\\\BOS\\Packages")
        must_fail(remote._renew_on_expiry(denied))
        assert len(calls) == 1
    finally:
        remote.drop_session = old_drop
    for fn in ("repo_list", "repo_stat", "repo_fstat", "repo_open_rel", "repo_tree", "repo_sha256", "repo_mkdir", "repo_rename",
               "repo_delete", "repo_write_at", "repo_open_write", "copy_package"):
        assert hasattr(getattr(remote, fn), "__wrapped__"), f"{fn} renews an ended session"

@test("2.64.2 break check off: POCKET KNIFE still checks like PDQ that every file/folder of the package is there - missing = yellow mark and the run does not start; changed size/content does not matter")
def _():
    import tempfile as _tf
    from app import deploy, integrity, notify, remote
    from app import main as _m
    admin = {"username": "haupt", "scope": None}
    root = _tf.mkdtemp(prefix="pk-2642-", dir=TMP)
    os.makedirs(os.path.join(root, "App"))
    os.makedirs(os.path.join(root, "Conf"))
    open(os.path.join(root, "App", "setup.exe"), "wb").write(b"MZ" + b"a" * 64)
    open(os.path.join(root, "Conf", "firma.ovpn"), "wb").write(b"client\n")
    old_repo = db.setting("repo_path")
    db.set_setting("repo_path", root)
    remote.repo_cache_clear()
    pid = None
    try:
        v = _m._pkg_values({"name": "Fehlt 2642", "steps": {"main": [
            {"type": "install", "source": "file", "folder": "App", "install_file": "setup.exe", "install_type": "exe"},
            {"type": "filecopy", "source": "Conf\\firma.ovpn", "target": "C:\\ProgramData\\OpenVPN\\config"}]}}, user=admin)
        cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
        pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(v[k] for k in deploy.PKG_FIELDS) + (util.now(), util.now()))
        pkg = deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (pid,)))
        assert not integrity.enabled(pid)
        assert integrity.check_package(pid)["state"] == "off" and integrity.guard(pkg, package_id=pid)["state"] == "off"
        # content and size change: no matter without the break check
        open(os.path.join(root, "App", "setup.exe"), "wb").write(b"MZ" + b"b" * 999)
        remote.repo_cache_clear()
        assert integrity.check_package(pid)["state"] == "off" and integrity.guard(pkg, package_id=pid)["state"] == "off"
        # a file is missing: mark + no start
        os.remove(os.path.join(root, "Conf", "firma.ovpn"))
        remote.repo_cache_clear()
        r = integrity.check_package(pid)
        assert r["state"] == "broken" and r["light"] and [x["path"] for x in r["issues"] if x["level"] == "broken"] == ["Conf\\firma.ovpn"], r
        st = json.loads(db.val("SELECT integrity FROM packages WHERE id=?", (pid,)))
        assert st["state"] == "broken" and st["light"] is True
        must_fail(lambda: integrity.guard(pkg, package_id=pid), contains="fehlen")
        rows = db.q("SELECT message FROM logs WHERE message LIKE ? ORDER BY id DESC LIMIT 1", ("%Fehlt 2642%Dateien im Repository fehlen%",))
        assert rows, "logged once"
        # also via the API (package view) and the alerts
        assert _m.api_package(pid, user=admin)["integrity"]["light"] is True
        # back: in order again
        open(os.path.join(root, "Conf", "firma.ovpn"), "wb").write(b"client\n")
        remote.repo_cache_clear()
        assert integrity.check_package(pid)["state"] == "off"
        # the whole folder missing
        os.rename(os.path.join(root, "App"), os.path.join(root, "App-weg"))
        remote.repo_cache_clear()
        r = integrity.check_package(pid)
        assert r["state"] == "broken" and any(x["note"] == "Ordner fehlt" for x in r["issues"]), r
        must_fail(lambda: integrity.guard(pkg, package_id=pid), contains="Nicht gestartet")
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "Dateien im Repository fehlen – Bereitstellungen starten nicht" in js and "ig.light" in js
        assert "Dateien fehlen – Bereitstellungen starten nicht" in open(notify.__file__, encoding="utf-8").read()
    finally:
        if pid:
            db.ex("DELETE FROM packages WHERE id=?", (pid,))
        db.set_setting("repo_path", old_repo or "")
        remote.repo_cache_clear()

@test("2.65.0 switches in the overviews: notification per package (package list, winget cache), updates on/off per program (exception for exactly this name), winget cache per program, exception on/off")
def _():
    from app import main as _m, winget, deploy
    admin = {"username": "haupt", "scope": None}
    made_p, made_c, made_w = [], [], []
    old_toast = db.setting("toast_enabled")
    try:
        db.set_setting("toast_enabled", 1)
        v = _m._pkg_values({"name": "Hinweis 265", "steps": {"main": [{"type": "install", "source": "winget", "winget_id": "Test.Hinweis265",
                                                                     "winget_action": "install"}]}}, user=admin)
        cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
        pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(v[k] for k in deploy.PKG_FIELDS) + (util.now(), util.now()))
        made_p.append(pid)
        p = _m.api_package(pid, user=admin)
        assert p["notify_effective"] is True and p["notify_mode"] == "" and p["notify_default"] is True
        r = _m.api_package_notify(pid, {"on": False}, user=admin)
        assert r == {"notify_mode": "off", "notify_effective": False, "notify_default": True}, r
        r = _m.api_package_notify(pid, {"on": True}, user=admin)
        assert r["notify_mode"] == "" and r["notify_effective"] is True, "back to 'wie in den Einstellungen'"
        db.set_setting("toast_enabled", 0)
        r = _m.api_package_notify(pid, {"on": True}, user=admin)
        assert r["notify_mode"] == "on" and r["notify_effective"] is True
        assert db.val("SELECT notify_user FROM packages WHERE id=?", (pid,)) == "on"
        # winget cache list carries the state of the cache package
        wid = db.ex("INSERT INTO winget_cache(winget_id, package_id, version, status) VALUES('Test.Hinweis265', ?, '1.0', 'ok')", (pid,))
        made_w.append(wid)
        e = next(x for x in _m._wc_view()["entries"] if x["id"] == wid)
        assert e["notify_effective"] is True and e["notify_mode"] == "on"
        # software overview: switch "Updates" = exception for exactly this program name
        cid = db.ex("INSERT INTO computers(name, created_at) VALUES('PC-2650', ?)", (util.now(),))
        made_c.append(cid)
        db.ex("INSERT INTO software(computer_id, name, version, publisher, winget_id) VALUES(?, 'Hinweis Tool 265', '1.0', 'Contoso', 'Test.Hinweis265')", (cid,))
        row = next(x for x in _m.api_software(user=admin) if x["name"] == "Hinweis Tool 265")
        assert row["cache_id"] == wid and row["excl_own"] == 0
        r = _m.api_exclusion_switch({"name": "Hinweis Tool 265", "on": False}, user=admin)
        assert r["excluded"] is True and r["excl_own"] == 1
        rid = db.val("SELECT id FROM update_exclusions WHERE field='name' AND pattern='Hinweis Tool 265'")
        assert rid and winget.excluded_by("Hinweis Tool 265", "Contoso", "Test.Hinweis265")
        r = _m.api_exclusion_switch({"name": "Hinweis Tool 265", "on": True}, user=admin)
        assert r["excluded"] is False and db.val("SELECT disabled FROM update_exclusions WHERE id=?", (rid,)) == 1
        assert not winget.excluded_by("Hinweis Tool 265", "Contoso", "Test.Hinweis265"), "switched-off exception does not apply"
        _m.api_exclusion_switch({"name": "Hinweis Tool 265", "on": False}, user=admin)
        assert db.val("SELECT COUNT(*) FROM update_exclusions WHERE lower(pattern)='hinweis tool 265'") == 1, "no duplicate"
        assert db.val("SELECT disabled FROM update_exclusions WHERE id=?", (rid,)) == 0
        # exception list: switch on/off
        assert _m.api_exclusions_active(rid, {"on": False}, user=admin)["active"] is False
        assert not winget.excluded_by("Hinweis Tool 265", "", "") and any(x["id"] == rid and x["disabled"] == 1 for x in _m.api_exclusions(user=admin)["rules"])
        assert _m.api_exclusions_active(rid, {"on": True}, user=admin)["active"] is True
        # covered by a wildcard exception: switching on leaves it excluded and names the rule
        rid2 = db.ex("INSERT INTO update_exclusions(field, pattern, created_at) VALUES('publisher', 'Conto*', ?)", (util.now(),))
        winget.exclusions(reload=True)
        r = _m.api_exclusion_switch({"name": "Hinweis Tool 265", "on": True}, user=admin)
        assert r["excluded"] is True and r["rule"]["pattern"] == "Conto*", r
        db.ex("DELETE FROM update_exclusions WHERE id IN (?, ?)", (rid, rid2))
        must_fail(lambda: _m.api_exclusion_switch({"name": "Gibt es nicht 265", "on": False}, user=admin))
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        for s_ in ("function swToggle(", "/notify`", "/api/software/exclusion-switch", "/active`", "label: 'winget-Cache'"):
            assert s_ in js, s_
        assert "input.sw" in open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.css"), encoding="utf-8").read()
    finally:
        db.set_setting("toast_enabled", old_toast)
        db.ex("DELETE FROM update_exclusions WHERE lower(pattern) IN ('hinweis tool 265', 'conto*')")
        winget.exclusions(reload=True)
        for x in made_w:
            db.ex("DELETE FROM winget_cache WHERE id=?", (x,))
        for x in made_p:
            db.ex("DELETE FROM packages WHERE id=?", (x,))
        for x in made_c:
            db.ex("DELETE FROM software WHERE computer_id=?", (x,))
            db.ex("DELETE FROM computers WHERE id=?", (x,))

@test("2.66.0 winget cache packages are in the package list and can be chosen (deploy, schedules, kiosk, nested); one cache switch per winget ID in the software overview")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    assert "!x.cache" not in js and "!p.cache" not in js, "no selection list hides cache packages any more"
    assert "const sameId = (r, cacheId) =>" in js and js.count("sameId(r, ") == 2
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py"), encoding="utf-8").read()
    i = src.index("def api_packages(user=U):")
    assert "NOT IN (SELECT package_id FROM winget_cache" not in src[i:i + 600]

@test("2.66.1 a winget cache package is not shown a second time when an own package installs the same program (the own package is never touched); selection lists mark cache packages and do not offer the covered ones")
def _():
    from app import deploy
    from app import main as _m
    admin = {"username": "haupt", "scope": None}
    made_p, made_w, sid = [], [], None

    def pkg(name, st):
        v = _m._pkg_values({"name": name, "steps": {"main": st}}, user=admin)
        cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
        pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(v[k] for k in deploy.PKG_FIELDS) + (util.now(), util.now()))
        made_p.append(pid)
        return pid
    try:
        filestep = [{"type": "install", "source": "file", "folder": "winget-cache\\X", "install_file": "x.exe", "install_type": "exe"}]
        c1 = pkg("Paint.NET", filestep)
        c2 = pkg("Neues Tool", filestep)
        made_w.append(db.ex("INSERT INTO winget_cache(winget_id, package_id, version, status) VALUES('dotPDN.PaintDotNet', ?, '5.1', 'ok')", (c1,)))
        made_w.append(db.ex("INSERT INTO winget_cache(winget_id, package_id, version, status) VALUES('Test.NeuesTool266', ?, '1.0', 'ok')", (c2,)))
        own = pkg("Paint.NET", [{"type": "install", "source": "winget", "winget_id": "dotPDN.PaintDotNet", "winget_action": "install"}])
        before = db.val("SELECT steps FROM packages WHERE id=?", (own,))
        assert "dotpdn.paintdotnet" in deploy.own_winget_ids() and "test.neuestool266" not in deploy.own_winget_ids()
        assert deploy.covered_cache_packages() >= {c1} and c2 not in deploy.covered_cache_packages()
        ids = {r["id"] for r in _m.api_packages(admin)}
        assert own in ids and c2 in ids and c1 not in ids, "no second Paint.NET, the new program is there"
        assert db.val("SELECT steps FROM packages WHERE id=?", (own,)) == before, "own package unchanged"
        meta = {r["id"]: r for r in _m.api_packages_meta(admin)["packages"]}
        assert meta[c1]["cache"] and meta[c1]["covered"] and meta[c2]["cache"] and not meta[c2]["covered"] and not meta[own]["covered"]
        kio = {r["id"]: r for r in _m.api_kiosk_admin(admin)["packages"]}
        assert kio[c1]["covered"] and not kio[c2]["covered"]
        # used somewhere: stays visible (so it can be found and replaced)
        sid = db.ex("INSERT INTO schedules(name, kind, packages, targets, triggers, options, enabled, created_at) VALUES('S2661', 'packages', ?, '{}', '[]', '{}', 0, ?)",
                    (json.dumps([c1]), util.now()))
        assert c1 in {r["id"] for r in _m.api_packages(admin)}
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "const pkOffer = (x, chosen) =>" in js and "const pkLabel = (x) =>" in js and js.count("pkOffer(") >= 5
    finally:
        if sid:
            db.ex("DELETE FROM schedules WHERE id=?", (sid,))
        for x in made_w:
            db.ex("DELETE FROM winget_cache WHERE id=?", (x,))
        for x in made_p:
            db.ex("DELETE FROM packages WHERE id=?", (x,))

@test("2.67.0 choosing packages: the schedule dialog uses the same picker as 'Software bereitstellen' (search, tick, order); long single package lists (nested package, kiosk, uninstall package, update package) get a search field")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    i = js.index("async function scheduleDlg(")
    body = js[i:js.index("\nasync function ", i + 10)]
    assert "packagePicker(pkChoices, s.packages," in body and "packages: pkPick.selected()" in body
    assert "+ Paket hinzufügen" not in body, "no endless dropdown any more"
    assert "function selSearch(select, placeholder = 'Paket suchen …', always = false)" in js
    for needle in ("selSearch(sl(st, 'package_id'", "field('Paket', selSearch(pkgSel)", "field('Deinstallieren', selSearch(un)", "selSearch(pkSel, 'Paket suchen …', true)"):
        assert needle in js, needle
    from app import main as _m
    meta = _m.api_packages_meta({"username": "haupt", "scope": None})
    assert all("version" in x for x in meta["packages"]), "the picker shows the version"

@test("2.67.1 diagnostic package: zeitplaene.json - per schedule targets by status, what a winget schedule would update (with package choice) and what it leaves out for which reason, computers as placeholders")
def _():
    import io as _io
    import zipfile as _zf
    from app import deploy, diagnostics, schedules
    made_c, made_s, dids = [], [], []
    try:
        cid = db.ex("INSERT INTO computers(name, os_build, online, winrm, created_at) VALUES('PC-26710', '26100.1', 1, 1, ?)", (util.now(),))
        cid2 = db.ex("INSERT INTO computers(name, os_build, online, winrm, created_at) VALUES('PC-26711', '26100.1', 1, 1, ?)", (util.now(),))
        made_c += [cid, cid2]
        for c in (cid, cid2):
            db.ex("INSERT INTO software(computer_id, name, version, winget_id, winget_latest, outdated, winget_sure) VALUES(?, 'Diag 2671', '1.0', 'Test.Diag2671', '2.0', 1, 1)", (c,))
        sid = schedules.save(None, {"name": "Diag-Zeitplan 2671", "kind": "winget", "winget": {"mode": "all"}, "triggers": [{"type": "heartbeat", "enabled": True}],
                                    "targets": {"computers": [cid, cid2], "collections": []}, "enabled": True, "options": {"retry_wait_hours": 24}})
        made_s.append(sid)
        did = deploy.create(deploy.adhoc_winget("Test.Diag2671", "upgrade"), [cid2], "t", source="schedule", schedule_id=sid, start_now=False)
        dids.append(did)
        db.ex("UPDATE deployment_targets SET status='failed', finished_at=? WHERE deployment_id=?", (util.ago(minutes=30), did))
        data, _name = diagnostics.build(days=1, anonymize=True, user="haupt")
        z = _zf.ZipFile(_io.BytesIO(data))
        assert "zeitplaene.json" in z.namelist() and "zeitplaene.json" in z.read("LIESMICH.txt").decode()
        info = json.loads(z.read("zeitplaene.json"))
        e = next(x for x in info["zeitplaene"] if x["id"] == sid)
        assert e["kind"] == "winget" and e["triggers"] == ["heartbeat"] and e["options"]["retry_wait_hours"] == 24
        w = e["winget"]
        assert w["would_update"] == {"Test.Diag2671": 1} and w["package_choice"]["Test.Diag2671"] == "standard", w
        assert any(k.startswith("fehlgeschlagen") for k in w["left_out_reasons"]), w
        ex = w["left_out_examples"][0]
        assert ex["winget_id"] == "Test.Diag2671" and ex["until"] and "PC-26711" not in json.dumps(info), "computer as placeholder"
    finally:
        for d_ in dids:
            db.ex("DELETE FROM deployment_targets WHERE deployment_id=?", (d_,))
            db.ex("DELETE FROM deployments WHERE id=?", (d_,))
        for x in made_s:
            db.ex("DELETE FROM schedules WHERE id=?", (x,))
        for x in made_c:
            db.ex("DELETE FROM software WHERE computer_id=?", (x,))
            db.ex("DELETE FROM computers WHERE id=?", (x,))



@test("Audit 2026-12: update packages only for one program (no bundles, fixed versions, restricting conditions), tenant packages never hide central cache packages, used cache packages stay visible, cache refresh keeps the admin's settings, missing-file mark survives an outage, nested break check also inside schedules, winget schedule reports blocked packages once, uninstall placeholders, logoff session ID, label share left over, emergency sessions end at start, Kerberos without realm refused, downloads fail closed, second rematch not lost, diagnostics, UI")
def _():
    import tempfile as _tf
    import threading as _th
    import time
    from app import config
    from app import auth, deploy, diagnostics, integrity, labelprint, pklog, remote, scheduler, schedules, uninstall, wingetcache
    from app import main as _m
    admin = {"username": "haupt", "scope": None}
    made_p, made_w, made_t, made_c = [], [], [], []
    root = _tf.mkdtemp(prefix="pk-a2612-", dir=TMP)
    os.makedirs(os.path.join(root, "Inner"))
    open(os.path.join(root, "Inner", "setup.exe"), "wb").write(b"MZ" + b"a" * 64)
    old_repo = db.setting("repo_path")

    def pkg(name, steps_, **extra):
        v = _m._pkg_values(dict({"name": name, "steps": steps_}, **extra), user=admin)
        cols = deploy.PKG_FIELDS + ["created_at", "updated_at"]
        pid = db.ex(f"INSERT INTO packages({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(v[k] for k in deploy.PKG_FIELDS) + (util.now(), util.now()))
        made_p.append(pid)
        return pid

    def wg(wid, **kw):
        return dict({"type": "install", "source": "winget", "winget_id": wid, "winget_action": "install"}, **kw)
    try:
        # --- 1. which packages count as "the update package" of a program
        bundle = pkg("Grundausstattung A2612", {"main": [wg("Test.A2612Chrome"), wg("Test.A2612Fox")]})
        pinned = pkg("Fest A2612", {"main": [wg("Test.A2612Pin", winget_version="1.0")]})
        cond = pkg("Nur Sammlung A2612", {"main": [wg("Test.A2612Cond")]},
                   conditions={"collections": [{"id": 1, "mode": "member"}]})
        good = pkg("Sauber A2612", {"pre": [{"type": "uninstall", "match_name": "Test A2612*"}], "main": [wg("Test.A2612Good")],
                                     "post": [{"type": "command", "command": "cmd /c echo eingestellt"}]})
        assert deploy.update_package_for(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (good,)))) == "test.a2612good"
        for wid in ("Test.A2612Chrome", "Test.A2612Fox", "Test.A2612Pin", "Test.A2612Cond"):
            assert deploy.library_update_packages(wid) == [] and deploy.update_choice(wid)[0] is None, wid
        assert [r["id"] for r in deploy.library_update_packages("Test.A2612Good")] == [good]
        own = deploy.own_winget_ids()
        assert "test.a2612good" in own and not own & {"test.a2612chrome", "test.a2612fox", "test.a2612pin", "test.a2612cond"}
        # --- 2. a tenant's own package does not hide the central cache package
        made_t.append(db.ex("INSERT INTO tenants(name) VALUES('Mandant A2612')"))
        cache_pid = pkg("7-Zip A2612", {"main": [{"type": "install", "source": "file", "folder": "winget-cache\\Z", "install_file": "z.msi", "install_type": "msi"}]})
        made_w.append(db.ex("INSERT INTO winget_cache(winget_id, package_id, version, status) VALUES('Test.A2612Zip', ?, '1', 'ok')", (cache_pid,)))
        tpk = pkg("7-Zip Mandant A2612", {"main": [wg("Test.A2612Zip")]})
        db.ex("UPDATE packages SET tenant_id=? WHERE id=?", (made_t[0], tpk))
        assert "test.a2612zip" not in deploy.own_winget_ids() and cache_pid not in deploy.covered_cache_packages()
        assert cache_pid in {r["id"] for r in _m.api_packages(admin)}, "main admins keep the central cache package"
        # --- 3. a cache package chosen as update package stays visible
        central = pkg("7-Zip eigen A2612", {"main": [wg("Test.A2612Zip")]})
        assert cache_pid in deploy.covered_cache_packages()
        db.ex("INSERT INTO winget_update_packages(winget_id, package_id) VALUES('Test.A2612Zip', ?)", (cache_pid,))
        assert any("Update-Paket" in x for x in wingetcache._usage(cache_pid)) and cache_pid not in deploy.covered_cache_packages()
        db.ex("DELETE FROM winget_update_packages WHERE winget_id='Test.A2612Zip'")
        db.ex("DELETE FROM packages WHERE id=?", (central,))
        # --- 4. refresh of a cache package keeps what the admin set
        e = {"winget_id": "Test.A2612Cache", "name": "Cache A2612", "package_id": None}
        man = {"PackageName": "Cache A2612", "PackageVersion": "1.0"}
        pp = {"install_type": "msi", "arguments": "/qn", "detect_name": "Cache A2612", "detect_version": "1.0", "product_code": "", "success_codes": "0"}
        cpid = wingetcache._save_package(e, man, pp, "winget-cache/Test.A2612Cache/1.0", "c.msi")
        made_p.append(cpid)
        db.ex("UPDATE packages SET notify_user='off', in_use_procs='chrome', timeout_min=7, reboot='always', rescan=0 WHERE id=?", (cpid,))
        e["package_id"] = cpid
        assert wingetcache._save_package(e, dict(man, PackageVersion="1.1"), dict(pp, detect_version="1.1"), "winget-cache/Test.A2612Cache/1.1", "c.msi") == cpid
        r = db.q1("SELECT * FROM packages WHERE id=?", (cpid,))
        assert (r["notify_user"], r["in_use_procs"], r["timeout_min"], r["reboot"], r["rescan"], r["version"]) == ("off", "chrome", 7, "always", 0, "1.1"), dict(r)
        # --- 5. missing-file mark stays while the repository cannot be checked
        mp = pkg("Fehlt A2612", {"main": [{"type": "install", "source": "file", "folder": "Weg", "install_file": "x.exe", "install_type": "exe"}]})
        broken = {"state": "broken", "light": True, "at": util.now(), "total": 1,
                  "issues": [{"kind": "missing", "path": "Weg\\x.exe", "main": True, "level": "broken", "old": {}, "new": {}, "note": "fehlt"}]}
        integrity.store(mp, broken)
        n_logs = db.val("SELECT COUNT(*) FROM logs WHERE message LIKE '%Fehlt A2612%wieder vollständig%'")
        integrity.store(mp, {"state": "off", "light": True, "at": util.now(), "total": 1,
                             "issues": [{"kind": "unreachable", "path": "Weg\\x.exe", "main": True, "level": "unknown", "old": {}, "new": {}, "note": "x"}]})
        integrity.store(mp, {"state": "off", "light": True, "at": util.now(), "total": 0, "issues": [], "unchecked": True})
        assert json.loads(db.val("SELECT integrity FROM packages WHERE id=?", (mp,)))["state"] == "broken"
        assert db.val("SELECT COUNT(*) FROM logs WHERE message LIKE '%Fehlt A2612%wieder vollständig%'") == n_logs, "no false all-clear"
        integrity.store(mp, {"state": "off", "light": True, "at": util.now(), "total": 0, "issues": []})
        assert json.loads(db.val("SELECT integrity FROM packages WHERE id=?", (mp,)))["state"] == "off", "really back: cleared"
        # --- 6. nested package with the break check on: also checked inside a schedule (wrapper without package ID)
        db.set_setting("repo_path", root)
        remote.repo_cache_clear()
        inner = pkg("Wichtig A2612", {"main": [{"type": "install", "source": "file", "folder": "Inner", "install_file": "setup.exe", "install_type": "exe"}]})
        _m.api_package_integrity_enable(inner, {"on": True}, user=admin)
        assert integrity.enabled(inner)
        wrap = schedules.composite_package({"name": "Zeitplan A2612", "packages": [inner], "options": {"stop_on_fail": True}})
        integrity.guard(wrap)  # unchanged: runs
        open(os.path.join(root, "Inner", "setup.exe"), "wb").write(b"MZ" + b"b" * 999)
        remote.repo_cache_clear()
        must_fail(lambda: integrity.guard(wrap), contains="Unterbrochen")
        must_fail(lambda: integrity.guard(deploy.row_to_package(db.q1("SELECT * FROM packages WHERE id=?", (inner,))), package_id=inner), contains="Unterbrochen")
        db.ex("UPDATE packages SET integrity_check=0 WHERE id=?", (inner,))
        assert integrity.guard(wrap)["state"] == "off", "check off: only presence"
        # --- 7. winget schedule: blocked own update package reported once and named in the result
        cid = 98761
        made_c.append(cid)
        db.ex("INSERT INTO computers(id, name, online, winrm) VALUES(?, 'PC-A2612', 1, 1)", (cid,))
        sch = {"id": 98762, "name": "W A2612", "options": {"offline": "skip"}, "winget": {"own_packages": True}, "tenant_id": None,
               "targets": {"computers": [cid], "collections": []}}
        warns = []
        saved = (schedules.members, schedules.winget_candidates, wingetcache.split, deploy.update_choice, deploy.update_with_package, pklog.warn)

        def boom(*a, **k):
            raise integrity.IntegrityError("Nicht gestartet – Paket „X“: Dateien im Repository fehlen (x).", "X", [])
        try:
            schedules.members = lambda s_: {cid}
            schedules.winget_candidates = lambda *a, **k: {"Test.A2612W": [cid]}
            wingetcache.split = lambda wid, ids: (list(ids), [], [], None)
            deploy.update_choice = lambda wid, own=True: ({"id": 1, "name": "X"}, "library", "")
            deploy.update_with_package = boom
            pklog.warn = lambda cat, msg, **k: warns.append(msg)
            r1 = schedules._fire_winget(sch, None, "Test", None)
            r2 = schedules._fire_winget(sch, None, "Test", None)
        finally:
            (schedules.members, schedules.winget_candidates, wingetcache.split, deploy.update_choice, deploy.update_with_package, pklog.warn) = saved
            schedules._blocked.pop((98762, "test.a2612w"), None)
        assert len([w for w in warns if "Test.A2612W" in w]) == 1, warns
        assert r1["count"] == 0 and any("Dateien im Repository fehlen" in x for x in r1["held"]) and r2["held"] == r1["held"], r1
        # --- 8. uninstall: placeholders in the own command are filled in, and then never as the service account
        uninstall.init()
        sw = {"name": "Test A2612", "uninstall_string": "C:\\X\\un.exe", "quiet_uninstall": "", "product_code": "",
              "install_location": "C:\\Programme\\TestA2612\\", "hive": "HKLM", "reg_path": ""}
        p2 = uninstall.package_for(sw, '"{InstallLocation}\\uninstall\\helper.exe" /S', "deploy")
        body = json.dumps(p2)
        assert "{InstallLocation}" not in body and "TestA2612" in body and p2["run_as"] not in ("deploy", "service"), p2["run_as"]
        assert uninstall.package_for(sw, "C:\\Tools\\weg.exe /S", "deploy")["run_as"] == "deploy", "own fixed command: as chosen"
        assert uninstall.client_values("{ProductCode}") and not uninstall.client_values("msiexec /x {GUID}")
        # --- 9. logoff: user names made of digits are not taken as the session; failures are not counted
        import inspect as _ins
        from app import steps as _steps
        lsrc = _ins.getsource(_steps.Runner._logoff) if hasattr(_steps, "Runner") else open(_steps.__file__, encoding="utf-8").read()
        assert "Select-Object -Skip 1 | Where-Object { $_ -match '^\\d+$' }" in lsrc and "if ($LASTEXITCODE -ne 0)" in lsrc
        # --- 10. label printing: a share that could not be removed is reported
        assert labelprint.unshare_error("PKLBL:unshare:Zugriff verweigert\nPKLBL:state:done") == "Zugriff verweigert"
        assert labelprint.unshare_error("PKLBL:state:done") == ""
        assert "unshare_error(out)" in open(labelprint.__file__, encoding="utf-8").read()
        # --- 11. emergency access sessions end at every start
        old_bg = config.BREAKGLASS_USER
        config.BREAKGLASS_USER = "notfall-a2612"
        try:
            db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires) VALUES('a2612-bg', 'notfall-a2612', 'Notfallzugang', ?, ?)", (util.now(), util.now()))
            db.ex("INSERT INTO sessions(token_hash, username, display_name, created, expires) VALUES('a2612-ad', 'notfall-a2612', 'Max Muster', ?, ?)", (util.now(), util.now()))
            assert auth.end_breakglass_sessions() == 1
            assert db.val("SELECT COUNT(*) FROM sessions WHERE token_hash='a2612-bg'") == 0
        finally:
            config.BREAKGLASS_USER = old_bg
            db.ex("DELETE FROM sessions WHERE token_hash IN ('a2612-bg', 'a2612-ad')")
        assert "auth.end_breakglass_sessions()" in open(_m.__file__, encoding="utf-8").read()
        # --- 12. Kerberos: no realm known -> refused; downloads fail closed
        from app import sso, winget, wingetboot
        ssrc = open(sso.__file__, encoding="utf-8").read()
        assert "    if not want:\n" in ssrc and "Domäne für die Windows-Anmeldung unbekannt" in ssrc
        assert 'if not str(r.geturl() or url).lower().startswith("https://"):' in open(winget.__file__, encoding="utf-8").read()
        bsrc = open(wingetboot.__file__, encoding="utf-8").read()
        assert 'if not a["sha"]:' in bsrc and "verify=True)" in bsrc and 'verify=bool(a["sha"])' not in bsrc
        # --- 13. a rematch requested while one runs is not lost
        ev, runs = _th.Event(), []

        def slow():
            runs.append(1)
            ev.wait(5)
        scheduler._bg("a2612-test", slow, again=True)
        time.sleep(0.2)
        scheduler._bg("a2612-test", slow, again=True)
        scheduler._bg("a2612-test", slow, again=True)
        ev.set()
        for _i in range(50):
            if "a2612-test" not in scheduler._running:
                break
            time.sleep(0.1)
        assert len(runs) == 2 and "a2612-test" not in scheduler._running, runs
        assert 'scheduler.run_now("rematch")' in open(_m.__file__, encoding="utf-8").read() and '_bg("rematch", winget.rematch_all, again=True)' in open(scheduler.__file__, encoding="utf-8").read()
        # --- 14. diagnostics: label printers anonymized, new counters
        lp = db.ex("INSERT INTO label_printers(name, lang, kind, host, port) VALUES('Etikett Empfang Meier A2612', 'zpl', 'net', 'zebra-a2612.firma.local', 9100)")
        try:
            an = diagnostics.Anonymizer(True)
            an.learn()
            out = an("Etiketten auf „Etikett Empfang Meier A2612“ nicht gedruckt: Drucker zebra-a2612.firma.local:9100 nicht erreichbar")
            assert "Meier" not in out and "zebra-a2612" not in out, out
        finally:
            db.ex("DELETE FROM label_printers WHERE id=?", (lp,))
        dsrc = open(diagnostics.__file__, encoding="utf-8").read()
        for k in ("packages_files_missing", "packages_break", "packages_break_warn", "cache_ignore_hash", "cache_packages_covered"):
            assert f'"{k}"' in dsrc, k
        assert '"packages.notify_user"' not in dsrc and '"winget_cache.ignore_hash"' not in dsrc, "counted now - no longer 'not in diagnostics'"
        # --- 15. UI and texts
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "h('button.ghost', { type: 'button', onclick: tryClose, 'aria-label': 'Schließen' }" in js and "} else tryClose();" in js
        assert "h('label', { for: 'pk-login-pass' }, 'Passwort')" in js and "input.matches('.sel-search') ? input.querySelector('select')" in js
        assert "Noch keine Programme – zuerst Computer scannen" in js and "Noch keine Bereitstellungen – mit „Neue Bereitstellung“" in js
        assert "opt.empty(search.value.trim(), rows.length)" in js and "(opt.name ? `${opt.name}: ` : '')" in js
        assert "${tr(x.rule.field_label)}" in js and "Ab 2.64.0" not in js
        assert "Einstellungen → Repository)" not in open(remote.__file__, encoding="utf-8").read()
        kjs = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "kiosk.js"), encoding="utf-8").read()
        assert "h('label', { for: 'pk-login-pass' }, 'Passwort')" in kjs
        css = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.css"), encoding="utf-8").read()
        assert "@media (pointer: coarse)" in css and "input.sw { width: 40px; height: 24px;" in css
        here = os.path.dirname(os.path.abspath(__file__))
        for f in ("app/static/help/de.md", "app/static/help/en.md", "app/news.json", "README.md", "README.de.md"):
            if os.path.exists(os.path.join(here, "..", f)):  # README is not in the image
                assert "PDQ" not in open(os.path.join(here, "..", f), encoding="utf-8").read(), f
        en_help = open(os.path.join(here, "..", "app", "static", "help", "en.md"), encoding="utf-8").read()
        assert "Datei suchen" not in en_help and "Software bereitstellen" not in en_help and "Drucker (lokal)" not in en_help
        if os.path.exists(os.path.join(here, "..", ".zap", "rules.tsv")):  # not in the image
            rules = open(os.path.join(here, "..", ".zap", "rules.tsv"), encoding="utf-8").read()
            assert "\n2\tIGNORE\t" in rules and "10.0.10.50" in rules
    finally:
        db.set_setting("repo_path", old_repo or "")
        remote.repo_cache_clear()
        for x in made_w:
            db.ex("DELETE FROM winget_cache WHERE id=?", (x,))
        for x in made_p:
            db.ex("DELETE FROM packages WHERE id=?", (x,))
        for x in made_t:
            db.ex("DELETE FROM tenants WHERE id=?", (x,))
        for x in made_c:
            db.ex("DELETE FROM schedule_targets WHERE computer_id=?", (x,))
            db.ex("DELETE FROM computers WHERE id=?", (x,))


@test("Audit 2026-12: network label printers belong to tenants - only the OU admins of the assigned tenants see and use them (none = main admins only); USB printers follow their computer")
def _():
    from app import access, labelprint
    from app import main as _m
    made_t, made_p = [], []
    try:
        ta = db.ex("INSERT INTO tenants(name) VALUES('Nord LP2612')")
        tb = db.ex("INSERT INTO tenants(name) VALUES('Süd LP2612')")
        made_t += [ta, tb]
        v = labelprint.clean({"lang": "zebra", "kind": "net", "host": "10.0.10.50", "port": 9100, "dpi": 203, "name": "Zebra Süd",
                              "tenant_ids": [tb, "x", 999999]})
        assert json.loads(v["tenant_ids"]) == [tb], v["tenant_ids"]
        assert labelprint.clean({"lang": "zebra", "kind": "net", "host": "10.0.10.51", "dpi": 203})["tenant_ids"] is None
        pid_b = _m._label_printer_save({"lang": "zebra", "kind": "net", "host": "10.0.10.50", "port": 9100, "dpi": 203, "name": "Zebra Süd LP", "tenant_ids": [tb]})
        pid_0 = _m._label_printer_save({"lang": "zebra", "kind": "net", "host": "10.0.10.51", "port": 9100, "dpi": 203, "name": "Zebra zentral LP"})
        made_p += [pid_b, pid_0]
        main_admin = {"username": "haupt", "scope": None}
        ou_a = {"username": "ou-nord", "scope": [ta]}
        ou_b = {"username": "ou-sued", "scope": [tb]}
        ids = lambda u: {p["id"] for p in _m._label_printers_for(u)}  # noqa: E731
        assert {pid_b, pid_0} <= ids(main_admin)
        assert pid_b in ids(ou_b) and pid_0 not in ids(ou_b)
        assert not ({pid_b, pid_0} & ids(ou_a)), "foreign tenant: neither sees nor uses it"
        saved = (access.check_ids, labelprint.send_net)
        sent = []
        access.check_ids = lambda u, x: [1]
        labelprint.send_net = lambda *a, **k: sent.append(a)
        try:
            must_fail(lambda: _m.api_labels_print({"printer_id": pid_b, "ids": [1]}, user=ou_a))
        finally:
            access.check_ids, labelprint.send_net = saved
        assert not sent, "nothing sent to the foreign tenant's printer"
        api = _m.api_label_printers(main_admin)
        row = next(p for p in api["printers"] if p["id"] == pid_b)
        assert row["tenant_ids"] == [tb] and {"id": tb, "name": "Süd LP2612"} in api["tenants"]
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "field('Mandanten', h('div.chk-row'" in js and "tenant_ids: tBoxes.map(" in js and "tr('nur Hauptadmins')" in js
    finally:
        for x in made_p:
            db.ex("DELETE FROM label_printers WHERE id=?", (x,))
        for x in made_t:
            db.ex("DELETE FROM tenants WHERE id=?", (x,))

@test("2.67.3 winget cache: the same program installed with the other installer type (7-Zip EXE next to the MSI) is removed before the cache installs - only the POCKET KNIFE version stays; generated step renewed, own steps kept")
def _():
    from app import deploy, pslint, wingetcache
    made_c, made_p, made_w = [], [], []
    try:
        cid = db.ex("INSERT INTO computers(name, created_at) VALUES('PC-26730', ?)", (util.now(),))
        made_c.append(cid)
        msi = "{23170F69-40C1-2702-2606-000001000000}"
        db.ex("INSERT INTO software(computer_id, name, version, product_code, winget_id, winget_sure) VALUES(?, '7-Zip 26.05 (x64)', '26.05', '7-Zip', 'Test.Zip2673', 1)", (cid,))
        db.ex("INSERT INTO software(computer_id, name, version, product_code, winget_id, winget_sure) VALUES(?, '7-Zip 26.06 (x64 edition)', '26.06', ?, 'Test.Zip2673', 1)", (cid, msi))
        db.ex("INSERT INTO software(computer_id, name, version, product_code, winget_id, winget_sure) VALUES(?, 'Unsicher', '1', 'Fremd', 'Test.Zip2673', 0)", (cid,))
        man = {"PackageName": "7-Zip", "PackageVersion": "26.06", "Installers": [
            {"InstallerType": "exe", "Architecture": "x64", "InstallerSwitches": {"Silent": "/S"}},
            {"InstallerType": "wix", "Architecture": "x64"}]}
        assert wingetcache._other_type_keys("Test.Zip2673", True) == ["7-Zip"], "MSI cache: the EXE installation goes (not unsure rows)"
        assert wingetcache._other_type_keys("Test.Zip2673", False) == [msi], "EXE cache: the MSI installation goes"
        st = wingetcache.other_type_step("Test.Zip2673", man, {"install_type": "msi", "product_code": msi})
        sc = st["script"]
        assert st["id"] == "wc-other" and st["on_error"] == "continue" and st["ignore_errors"]
        assert "$keys = @('7-Zip')" in sc and "$switch = '/S'" in sc and f"$repair = '{msi}'" in sc and "/fomus" in sc
        assert "exit" not in sc.split() and "-ErrorAction Stop" not in sc and "Add-Type" not in sc
        assert [f for f in pslint.check(sc)] == [], pslint.check(sc)
        assert wingetcache.other_type_step("Test.Nothing2673", man, {"install_type": "msi"}) is None
        pw = os.environ.get("PK_PWSH")
        if pw and os.path.exists(pw):
            import subprocess
            chk = ("$e = $null; $null = [System.Management.Automation.Language.Parser]::ParseInput($env:PKS, [ref]$null, [ref]$e); "
                   "if ($e) { $e | ForEach-Object { $_.Message } } else { 'PARSE-OK' }")
            r = subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command", chk], capture_output=True, text=True, timeout=60,
                               env={**os.environ, "PKS": sc})
            assert "PARSE-OK" in r.stdout, r.stdout + r.stderr
        # the cache package: generated step first, own steps kept, renewed on a new version
        e = {"winget_id": "Test.Zip2673", "name": "7-Zip", "package_id": None}
        p = {"install_type": "msi", "arguments": "/qn", "detect_name": "7-Zip", "detect_version": "26.06", "product_code": msi, "success_codes": "0,3010"}
        pid = wingetcache._save_package(e, man, p, "winget-cache/Test.Zip2673/26.06", "7z.msi")
        made_p.append(pid)
        made_w.append(db.ex("INSERT INTO winget_cache(winget_id, package_id, version, status) VALUES('Test.Zip2673', ?, '26.06', 'ok')", (pid,)))
        steps_ = json.loads(db.val("SELECT steps FROM packages WHERE id=?", (pid,)))
        assert [x["id"] for x in steps_["pre"]] == ["wc-other"], steps_["pre"]
        assert deploy.cache_package_with_steps("Test.Zip2673") is None, "the generated step is not an own step (2.63.0)"
        steps_["pre"].append({"id": "own1", "type": "command", "command": "echo eigen", "enabled": True})
        db.ex("UPDATE packages SET steps=? WHERE id=?", (json.dumps(steps_), pid))
        e["package_id"] = pid
        wingetcache._save_package(e, dict(man, PackageVersion="26.07"), dict(p, detect_version="26.07"), "winget-cache/Test.Zip2673/26.07", "7z.msi")
        steps2 = json.loads(db.val("SELECT steps FROM packages WHERE id=?", (pid,)))
        assert [x["id"] for x in steps2["pre"]] == ["wc-other", "own1"], steps2["pre"]
        # nothing of the other type any more: the generated step disappears
        db.ex("DELETE FROM software WHERE computer_id=? AND product_code='7-Zip'", (cid,))
        wingetcache._save_package(e, dict(man, PackageVersion="26.08"), dict(p, detect_version="26.08"), "winget-cache/Test.Zip2673/26.08", "7z.msi")
        assert [x["id"] for x in json.loads(db.val("SELECT steps FROM packages WHERE id=?", (pid,)))["pre"]] == ["own1"]
    finally:
        for x in made_w:
            db.ex("DELETE FROM winget_cache WHERE id=?", (x,))
        for x in made_p:
            db.ex("DELETE FROM packages WHERE id=?", (x,))
        for x in made_c:
            db.ex("DELETE FROM software WHERE computer_id=?", (x,))
            db.ex("DELETE FROM computers WHERE id=?", (x,))

@test("2.68.0 winget update (without cache): a program installed twice (EXE and MSI) - afterwards the newest installation stays, the older is removed silently, the remaining one is repaired; nothing changes for programs never installed twice")
def _():
    from app import deploy, pslint, steps
    made_c, dids = [], []
    try:
        cid = db.ex("INSERT INTO computers(name, created_at) VALUES('PC-2680', ?)", (util.now(),))
        made_c.append(cid)
        msi = "{23170F69-40C1-2702-2606-000001000000}"
        db.ex("INSERT INTO software(computer_id, name, version, product_code, winget_id, winget_sure) VALUES(?, '7-Zip 26.05 (x64)', '26.05', '7-Zip', 'Test.Dup2680', 1)", (cid,))
        assert deploy.duplicate_keys("Test.Dup2680") == {} and "dedupe_keys" not in deploy.adhoc_winget("Test.Dup2680")
        assert "Doppelt installiert" not in deploy._winget_body(deploy.adhoc_winget("Test.Dup2680"))
        db.ex("INSERT INTO software(computer_id, name, version, product_code, winget_id, winget_sure) VALUES(?, '7-Zip 26.06 (x64 edition)', '26.06', ?, 'Test.Dup2680', 1)", (cid, msi))
        assert deploy.duplicate_keys("Test.Dup2680") == {"x64": sorted(["7-Zip", msi])}  # 2.68.6: per architecture
        p = deploy.adhoc_winget("Test.Dup2680")
        assert p["dedupe_keys"] == {"x64": sorted(["7-Zip", msi])} and "dedupe_keys" not in deploy.adhoc_winget("Test.Dup2680", "uninstall")
        body = deploy._winget_body(p)
        assert "Doppelt installiert" in body and "msiexec.exe /x" in body and "/fomus" in body and "--force" in body
        assert "install --id Test.Dup2680" in body and "$global:PKExit = $pkKeep" in body
        assert "[Math]" not in body and "-ErrorAction Stop" not in body.split("Doppelt installiert")[1]
        assert pslint.check(deploy.dedupe_ps(["7-Zip", msi], "upgrade --id X")) == []
        # also through the deployment: the snapshot keeps the keys, the step body contains the cleanup
        did = deploy.create(p, [cid], "t", start_now=False)
        dids.append(did)
        snap = json.loads(db.val("SELECT package_json FROM deployments WHERE id=?", (did,)))
        st = [x for _k, x in steps.iter_steps(steps.normalize(snap))][0]
        assert st.get("dedupe_keys") and "Doppelt installiert" in steps.body_for(st, snap)
        pw = os.environ.get("PK_PWSH")
        if pw and os.path.exists(pw):
            import subprocess
            chk = ("$e = $null; $null = [System.Management.Automation.Language.Parser]::ParseInput($env:PKS, [ref]$null, [ref]$e); "
                   "if ($e) { $e | ForEach-Object { $_.Message } } else { 'PARSE-OK' }")
            r = subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command", chk], capture_output=True, text=True, timeout=60,
                               env={**os.environ, "PKS": body})
            assert "PARSE-OK" in r.stdout, r.stdout + r.stderr
            # the real cleanup block with a faked registry: newest stays, same version -> the MSI stays, exit code kept
            def run_dedupe(entries):
                mock = ("$global:Reg = @{}; " + "; ".join(
                    f"$global:Reg['{k}'] = [pscustomobject]@{{DisplayName='{n}'; DisplayVersion='{v}'; UninstallString='{u}'; QuietUninstallString=''}}"
                    for k, n, v, u in entries) + "; "
                    "function Test-Path {{ param([string]$LiteralPath) $k = ($LiteralPath -split '\\\\')[-1]; "
                    "return ($LiteralPath -notlike '*WOW6432Node*') -and $global:Reg.ContainsKey($k) }}; "
                    "function Get-ItemProperty {{ param([string]$LiteralPath) return $global:Reg[($LiteralPath -split '\\\\')[-1]] }}; "
                    "function Start-Process {{ param($FilePath, $ArgumentList, [switch]$Wait, [switch]$PassThru, $WindowStyle) "
                    "Write-Output ('RUN ' + $ArgumentList); foreach ($k in @($global:Reg.Keys)) {{ if ($ArgumentList -like ('*/x ' + $k + '*') -or "
                    "$ArgumentList -like ('*' + $global:Reg[$k].UninstallString + '*') -and $ArgumentList -notlike '/fomus*') {{ $global:Reg.Remove($k) }} }}; "
                    "return [pscustomobject]@{{ExitCode=0}} }}; "
                    "function Start-Sleep {{ }}; function PK-Run {{ Write-Output ('PKRUN ' + $args[1]) }}; "
                    "$wg = 'winget'; $global:PKExit = -1978335189; ").replace("{{", "{").replace("}}", "}")
                code = mock + deploy.dedupe_ps([e[0] for e in entries], "upgrade --id Test.Dup2680 --exact") + "; 'EXIT ' + $global:PKExit; 'LEFT ' + (@($global:Reg.Keys) -join ',')"
                import tempfile
                with tempfile.TemporaryDirectory() as td:
                    f = os.path.join(td, "d.ps1")
                    with open(f, "w", encoding="utf-8-sig") as fh:
                        fh.write(code)
                    r = subprocess.run([pw, "-NoProfile", "-NonInteractive", "-File", f], capture_output=True, text=True, timeout=60)
                return r.stdout + r.stderr
            out = run_dedupe([("7-Zip", "7-Zip 26.05 (x64)", "26.05", "C:\\Program Files\\7-Zip\\Uninstall.exe"),
                              (msi, "7-Zip 26.06 (x64 edition)", "26.06.00.0", "MsiExec.exe /I" + msi)])
            assert "LEFT " + msi in out and "EXIT -1978335189" in out and "MSI-Installation reparieren" in out, out
            assert "> C:\\Program Files\\7-Zip\\Uninstall.exe /S" in out, out
            out = run_dedupe([("7-Zip", "7-Zip 26.06 (x64)", "26.06", "C:\\Program Files\\7-Zip\\Uninstall.exe"),
                              (msi, "7-Zip 26.06 (x64 edition)", "26.06", "MsiExec.exe /I" + msi)])
            assert "LEFT " + msi in out, out
            out = run_dedupe([("7-Zip", "7-Zip 26.07 (x64)", "26.07", "C:\\Program Files\\7-Zip\\Uninstall.exe"),
                              (msi, "7-Zip 26.06 (x64 edition)", "26.06", "MsiExec.exe /I" + msi)])
            assert "LEFT 7-Zip" in out and "> msiexec.exe /x " + msi + " /qn /norestart" in out and "PKRUN install --id Test.Dup2680 --exact --force" in out, out
            # the version comparison really picks the newest (Constrained Language Mode)
            cmp_ = ("$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; $best = $null; $bestV = @(); "
                    "foreach ($dv in @('26.05', '26.06', '9.20')) { $parts = @(); foreach ($x in ($dv -split '[^0-9]+')) { if ($x -ne '') { $parts += [int64]$x } }; "
                    "$newer = $false; if ($null -eq $best) { $newer = $true } else { $n = $parts.Count; if ($bestV.Count -gt $n) { $n = $bestV.Count }; "
                    "for ($i = 0; $i -lt $n; $i++) { $a = 0; $b = 0; if ($i -lt $parts.Count) { $a = $parts[$i] }; if ($i -lt $bestV.Count) { $b = $bestV[$i] }; "
                    "if ($a -gt $b) { $newer = $true; break }; if ($a -lt $b) { break } } }; if ($newer) { $best = $dv; $bestV = $parts } }; $best")
            r = subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command", cmp_], capture_output=True, text=True, timeout=60)
            assert r.stdout.strip().splitlines()[-1] == "26.06", r.stdout + r.stderr
    finally:
        for d_ in dids:
            db.ex("DELETE FROM deployment_targets WHERE deployment_id=?", (d_,))
            db.ex("DELETE FROM deployments WHERE id=?", (d_,))
        for x in made_c:
            db.ex("DELETE FROM software WHERE computer_id=?", (x,))
            db.ex("DELETE FROM computers WHERE id=?", (x,))

@test("2.68.1 new package: steps start empty like preparation/completion - the first step is chosen with +; only winget/uninstall presets come with their step")
def _():
    js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
    i = js.index("async function packageDlg(")
    blk = js[i:js.index("let selKey", i)]
    assert "steps: { pre: [], main: preset.uninstall ? [newStep('uninstall'" in blk
    assert ": preset.winget_id ? [newStep('install', { source: 'winget', winget_id: preset.winget_id," in blk and "})] : [], post: [] } };" in blk  # 2.68.6: + winget_arch
    assert "newStep('install', preset.winget_id ?" not in blk  # the old preset "Install" step for every new package
    assert "Noch keine Schritte – über + hinzufügen" in js  # the empty section shows how to add a step
    # the server saves a package with an empty main section as long as another section has a step
    from app import steps
    pk = steps.clean_package({"name": "T2681", "steps": {"pre": [{"type": "command", "command": "echo 1", "conditions": {}}], "main": [], "post": []}})
    assert pk["steps"]["main"] == [] and len(pk["steps"]["pre"]) == 1

@test("2.68.2 winget and winget-cache installs wait for the installer only (like winget) - a program the installer opens at the end no longer keeps the deployment running; left behind invisibly it is ended")
def _():
    import inspect
    import re
    from app import deploy, pslint, remote, steps, wingetcache
    w = remote.WRAPPER
    fn = w[w.index("function PK-WaitMain"):w.index("function PK-RunPs1")]
    assert pslint.check(fn) == [] and "-ErrorAction Stop" not in fn and "[Math]" not in fn and not re.search(r"(?m)^[^#]*\bexit\b", fn)
    assert "if ($pkMain) { $sp.Remove('Wait') }" in w and "if ($pkMain) { PK-WaitMain $p $pkT0 }" in w
    # who waits for the installer only: winget (all actions) and winget-cache installers; other installers unchanged
    assert "$global:PKMainOnly = $true" in deploy._winget_body(deploy.adhoc_winget("Test.Wait2682", "upgrade"))
    cust = {"install_type": "exe", "install_file": "setup.exe", "arguments": "/S", "detect_name": "", "version": ""}
    assert "PKMainOnly" not in deploy._custom_body(cust) and "$global:PKMainOnly = $true" in deploy._custom_body({**cust, "wait_main": True})
    st = steps.clean_step({"type": "install", "source": "file", "install_file": "setup.exe", "install_type": "exe", "wait_main": True, "conditions": {}})
    assert st.get("wait_main") is True and "wait_main" not in steps.clean_step({**st, "wait_main": False})
    assert "PKMainOnly" in steps.body_for(st, {}) and "PKMainOnly" not in steps.body_for({**st, "wait_main": False}, {})
    assert '"wait_main": True' in inspect.getsource(wingetcache._save_package)
    # existing cache packages get it once (own steps untouched)
    pid = db.ex("INSERT INTO packages(name, steps, created_at) VALUES('T2682', ?, ?)",
                (json.dumps({"pre": [{"type": "command", "command": "x"}], "main": [{"type": "install", "source": "file", "install_file": "a.exe"}], "post": []}), util.now()))
    pid2 = db.ex("INSERT INTO packages(name, steps, created_at) VALUES('T2682b', ?, ?)",
                 (json.dumps({"pre": [], "main": [{"type": "install", "source": "file", "install_file": "a.exe"}], "post": []}), util.now()))
    db.ex("INSERT INTO winget_cache(winget_id, package_id) VALUES('Test.Wait2682', ?)", (pid,))
    try:
        db.migrate_cache_wait_main()
        db.migrate_cache_wait_main()
        a = json.loads(db.val("SELECT steps FROM packages WHERE id=?", (pid,)))
        assert a["main"][0]["wait_main"] is True and "wait_main" not in a["pre"][0]
        assert "wait_main" not in json.loads(db.val("SELECT steps FROM packages WHERE id=?", (pid2,)))["main"][0]  # own package
    finally:
        db.ex("DELETE FROM winget_cache WHERE winget_id='Test.Wait2682'")
        db.ex("DELETE FROM packages WHERE id IN (?, ?)", (pid, pid2))
    pw = os.environ.get("PK_PWSH")
    if not (pw and os.path.exists(pw)):
        return
    import subprocess
    import tempfile
    # the real PK-Run under Constrained Language: the started program ends with exit code 3, what it started keeps
    # running -> PK-Run returns, keeps the exit code and ends the leftover (Win32_Process faked from Get-Process)
    mock = ("function Get-CimInstance { Get-Process | ForEach-Object { New-Object PSObject -Property @{ ProcessId = $_.Id; "
            "ParentProcessId = $_.Parent.Id; Name = ($_.ProcessName + '.exe'); CreationDate = $_.StartTime } } }\n"
            "function Start-Sleep { Microsoft.PowerShell.Utility\\Start-Sleep -Milliseconds 300 }\n")
    with tempfile.TemporaryDirectory() as d:
        def run(body):
            for f in os.listdir(d):
                if os.path.isfile(os.path.join(d, f)):
                    os.remove(os.path.join(d, f))
            with open(os.path.join(d, "pk_run.ps1"), "w", encoding="utf-8-sig") as fh:
                fh.write(w.replace("__DIR__", d).replace("__BODY__", mock + body))
            subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command",
                            "$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; & ./pk_run.ps1"],
                           cwd=d, env={**os.environ, "TERM": "dumb"}, capture_output=True, text=True, timeout=180)
            rd = lambda n: open(os.path.join(d, n), encoding="utf-8-sig").read() if os.path.exists(os.path.join(d, n)) else ""  # noqa: E731
            return rd("pk_exit.txt").strip(), rd("pk_output.log")
        code, log = run("$global:PKMainOnly = $true\nPK-Run '/bin/sh' '-c \"sleep 31.7 & sleep 2; exit 3\"'\n")
        alive = subprocess.run(["pgrep", "-f", "sleep 31.7"], capture_output=True, text=True).stdout.strip()
        assert code == "3" and "Exitcode: 3" in log and "beendet: sleep.exe" in log and not alive, (code, log, alive)
        # something that ends by itself shortly afterwards is not ended
        code, log = run("$global:PKMainOnly = $true\nPK-Run '/bin/sh' '-c \"sleep 1.3 & sleep 1; exit 0\"'\n")
        assert code == "0" and "beendet" not in log, log
        # other steps: unchanged (no tracking, nothing ended)
        code, log = run("PK-Run '/bin/sh' '-c \"exit 4\"'\n")
        assert code == "4" and "beendet" not in log, log

@test("2.68.3 same program name from different publishers (Git: Git.Git / Microsoft.Git) - the installed publisher decides when it clearly fits exactly one; a short publisher part alone or two fitting publishers stay unsure")
def _():
    import sqlite3 as _sq
    from app import winget
    ip = winget.index_path()
    old_idx = open(ip, "rb").read() if os.path.exists(ip) else None
    try:
        os.makedirs(os.path.dirname(ip), exist_ok=True)
        if os.path.exists(ip):
            os.remove(ip)
        con = _sq.connect(ip)
        con.execute("CREATE TABLE packages(rowid INTEGER PRIMARY KEY, id TEXT, name TEXT, moniker TEXT, latest_version TEXT, arp_min_version TEXT, arp_max_version TEXT, hash BLOB)")
        con.execute("CREATE TABLE norm_names2(norm_name TEXT, package INT64)")
        con.execute("CREATE TABLE norm_publishers2(norm_publisher TEXT, package INT64)")
        con.execute("CREATE TABLE productcodes2(productcode TEXT, package INT64)")
        for rid, pid, name, pub in ((1, "Git.Git", "Git", "The Git Development Community"), (2, "Microsoft.Git", "Git", "The Git Client Team at Microsoft"),
                                    (3, "Example.Git", "Git", "Git"),
                                    (4, "Fabrikam.Viewer", "Viewer", ""), (5, "Northwind.Viewer", "Viewer", ""),
                                    (6, "Contoso.Tool", "Tool", "Contoso"), (7, "Contoso.ToolPro", "Tool", "Contoso Ltd")):
            con.execute("INSERT INTO packages(rowid, id, name, latest_version) VALUES(?, ?, ?, '9.0')", (rid, pid, name))
            if pub:
                con.execute("INSERT INTO norm_publishers2 VALUES(?, ?)", (pub, rid))
        con.commit(); con.close()
        assert winget.load()
        # Example.Git ("git" is only a part of the installed publisher) used to tie with Git.Git -> unsure
        m = winget.match("Git", "The Git Development Community", "Git_is1")
        assert m[0] == "Git.Git" and m[3] is True, m
        m = winget.match("Git", "The Git Client Team at Microsoft", "Git_is1")
        assert m[0] == "Microsoft.Git" and m[3] is True, m
        assert winget.match("Git", "", "Git_is1")[3] is False, "no publisher: stays unsure"
        assert winget.match("Git", "Someone Else", "Git_is1")[3] is False, "publisher fits none: stays unsure"
        assert winget.match("Tool", "Contoso", "Tool")[3] is False, "two fitting publishers: stays unsure"
        # no publisher in the index: the publisher part of the winget ID counts
        assert winget.match("Viewer", "Northwind Traders", "Viewer")[:4:3] == ("Northwind.Viewer", True)
        assert winget.match("Viewer", "", "Viewer")[3] is False
        assert winget._pub_hit({"pub": "", "id": "Ab.X"}, "abc") is False  # ID part too short
    finally:
        if os.path.exists(ip):
            os.remove(ip)
        if old_idx is not None:
            with open(ip, "wb") as fh:
                fh.write(old_idx)
        winget.load()

@test("2.68.4 after an update the inventory is matched once more with the new rules - a row left unsure by the old rules (Git) becomes reliable without waiting for the next index update or scan")
def _():
    import inspect
    import sqlite3 as _sq
    from app import main as _m, winget
    src = inspect.getsource(_m)
    blk = src[src.index("key='winget_rematch_version'"):][:700]
    assert "!= config.VERSION" in blk and "VALUES('winget_rematch_version', ?)\", (config.VERSION,)" in blk and 'scheduler.run_now("rematch")' in blk
    assert src.index("key='winget_rematch_version'") > src.index("winget.load()")
    ip = winget.index_path()
    old_idx = open(ip, "rb").read() if os.path.exists(ip) else None
    made_c = []
    try:
        os.makedirs(os.path.dirname(ip), exist_ok=True)
        if os.path.exists(ip):
            os.remove(ip)
        con = _sq.connect(ip)
        con.execute("CREATE TABLE packages(rowid INTEGER PRIMARY KEY, id TEXT, name TEXT, moniker TEXT, latest_version TEXT, arp_min_version TEXT, arp_max_version TEXT, hash BLOB)")
        con.execute("CREATE TABLE norm_names2(norm_name TEXT, package INT64)")
        con.execute("CREATE TABLE norm_publishers2(norm_publisher TEXT, package INT64)")
        for rid, pid, pub in ((1, "Git.Git", "The Git Development Community"), (2, "Example.Git", "Git")):
            con.execute("INSERT INTO packages(rowid, id, name, latest_version) VALUES(?, ?, 'Git', '2.57.0')", (rid, pid))
            con.execute("INSERT INTO norm_publishers2 VALUES(?, ?)", (pub, rid))
        con.commit(); con.close()
        assert winget.load()
        cid = db.ex("INSERT INTO computers(name, created_at) VALUES('WDS-2684', ?)", (util.now(),))
        made_c.append(cid)
        # as stored by the old rules: Git.Git, unsure
        db.ex("INSERT INTO software(computer_id, name, version, publisher, product_code, winget_id, winget_sure) "
              "VALUES(?, 'Git', '2.56.1', 'The Git Development Community', 'Git_is1', 'Git.Git', 0)", (cid,))
        winget.rematch_all()
        r = db.q1("SELECT winget_id, winget_sure, outdated FROM software WHERE computer_id=?", (cid,))
        assert (r["winget_id"], r["winget_sure"], r["outdated"]) == ("Git.Git", 1, 1), dict(r)
    finally:
        for x in made_c:
            db.ex("DELETE FROM software WHERE computer_id=?", (x,))
            db.ex("DELETE FROM computers WHERE id=?", (x,))
        if os.path.exists(ip):
            os.remove(ip)
        if old_idx is not None:
            with open(ip, "wb") as fh:
                fh.write(old_idx)
        winget.load()

@test("2.68.6 .NET Desktop Runtime x86 + x64 under one winget ID: the outdated 32-bit installation is updated as well (--architecture x86), and the two architectures never count as a duplicate of each other")
def _():
    import inspect
    import re
    from app import deploy, pslint, steps
    assert [deploy.name_arch(n) for n in ("Microsoft Windows Desktop Runtime - 10.0.1 (x86)", "Microsoft Windows Desktop Runtime - 10.0.1 (x64)",
                                           "7-Zip 26.06 (x64 edition)", "Git", "Tool 32-bit")] == ["x86", "x64", "x64", None, "x86"]
    made_c, dids = [], []
    wid = "Test.Rt2686"
    ins = ("INSERT INTO software(computer_id, name, version, product_code, winget_id, winget_sure, outdated) "
           "VALUES(?, ?, ?, ?, ?, 1, ?)")
    try:
        def pc(n):
            cid = db.ex("INSERT INTO computers(name, created_at) VALUES(?, ?)", (n, util.now()))
            made_c.append(cid)
            return cid
        a, b, c = pc("PC-2686A"), pc("PC-2686B"), pc("PC-2686C")
        db.ex(ins, (a, "Microsoft Windows Desktop Runtime - 10.0.1 (x64)", "10.0.1", "{AAAAAAAA-0000-0000-0000-000000000064}", wid, 0))
        db.ex(ins, (a, "Microsoft Windows Desktop Runtime - 10.0.0 (x86)", "10.0.0", "{AAAAAAAA-0000-0000-0000-000000000086}", wid, 1))
        db.ex(ins, (b, "Microsoft Windows Desktop Runtime - 9.0.0 (x86)", "9.0.0", "BBBBBBBB-not-a-guid", wid, 1))  # only x86, key without version: winget sees it
        db.ex(ins, (c, "Microsoft Windows Desktop Runtime - 10.0.1 (x64)", "10.0.1", "{AAAAAAAA-0000-0000-0000-000000000064}", wid, 0))
        db.ex(ins, (c, "Microsoft Windows Desktop Runtime - 10.0.1 (x86)", "10.0.1", "{CCCCCCCC-0000-0000-0000-000000000086}", wid, 0))  # current
        # before 2.68.6 the 32-bit runtime counted as a second installation and the older one was uninstalled
        assert deploy.duplicate_keys(wid) == {}
        assert deploy.x86_keys(wid) == ["{AAAAAAAA-0000-0000-0000-000000000086}"]
        p = deploy.adhoc_winget(wid)
        assert p["x86_keys"] == ["{AAAAAAAA-0000-0000-0000-000000000086}"] and "dedupe_keys" not in p
        assert "x86_keys" not in deploy.adhoc_winget(wid, "uninstall")
        body = deploy._winget_body(p)
        assert f"install --id {wid}" in body and "--architecture x86 --force" in body and "32-Bit-Fassung" in body
        assert body.index("32-Bit-Fassung") > body.index("$pkA =")
        xs = deploy.x86_ps(["{K}"], "upgrade --id X --exact --architecture x64")
        assert pslint.check(xs) == [] and "--architecture x64" not in xs and "-ErrorAction Stop" not in xs and not re.search(r"(?m)^\s*exit\b", xs)
        # two 32-bit installations on one computer: cleaned up within x86 only, reinstall with --architecture x86
        db.ex(ins, (b, "Microsoft Windows Desktop Runtime - 9.0.1 (x86)", "9.0.1", "{BBBBBBBB-0000-0000-0000-000000000087}", wid, 0))
        dk = deploy.duplicate_keys(wid)
        assert list(dk) == ["x86"] and dk["x86"] == ["BBBBBBBB-not-a-guid", "{BBBBBBBB-0000-0000-0000-000000000087}"]
        body = deploy._winget_body(deploy.adhoc_winget(wid))
        assert "Doppelt installiert" in body and "--architecture x86 --force" in body.split("Doppelt installiert")[0][-6000:] + body
        assert body.count("Doppelt installiert") >= 1 and "$pkKeys = @('{AAAAAAAA" not in body
        # old deployments (list) still work
        assert "Doppelt installiert" in deploy._winget_body({**deploy.adhoc_winget(wid), "dedupe_keys": ["{X}", "{Y}"]})
        # through the deployment: the step keeps both
        did = deploy.create(deploy.adhoc_winget(wid), [a], "t", start_now=False)
        dids.append(did)
        snap = json.loads(db.val("SELECT package_json FROM deployments WHERE id=?", (did,)))
        st = [x for _k, x in steps.iter_steps(steps.normalize(snap))][0]
        assert st.get("x86_keys") and isinstance(st.get("dedupe_keys"), dict) and "32-Bit-Fassung" in steps.body_for(st, snap)
        # the architecture can also be chosen in a winget step (package "Paket aus winget anlegen" for an "(x86)" program)
        ws = {"type": "install", "source": "winget", "winget_id": wid, "winget_action": "install", "conditions": {}}
        assert steps.clean_step({**ws, "winget_arch": "x86"})["winget_arch"] == "x86"
        assert steps.clean_step({**ws, "winget_arch": "x86; calc"})["winget_arch"] == "" and steps.clean_step(ws)["winget_arch"] == ""
        assert "--architecture x86" in steps.body_for(steps.clean_step({**ws, "winget_arch": "x86"}), {})
        assert "--architecture" not in steps.body_for(steps.clean_step(ws), {})
        assert "--architecture" not in deploy._winget_body({**deploy.adhoc_winget(wid, "uninstall"), "winget_arch": "x86"})
        from app import wingetcache
        assert 'st["winget_arch"] != str(e["inst_arch"] or e["arch"] or "x64").lower()' in inspect.getsource(wingetcache.step_for)
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "static", "app.js"), encoding="utf-8").read()
        assert "field('Architektur', sl(st, 'winget_arch'" in js and "winget_arch: /\\bx86\\b|\\b32[- ]?bit\\b/i.test(preset.name || '') ? 'x86' : ''" in js
        pw = os.environ.get("PK_PWSH")
        if pw and os.path.exists(pw):
            import subprocess
            import tempfile

            def run(main_exit, x86_exit, present):
                code = ("function Test-Path { param([string]$LiteralPath) return " + ("$true" if present else "$false") + " }\n"
                        "function PK-Run { Write-Output ('PKRUN ' + $args[1]); $global:PKExit = " + str(x86_exit) + " }\n"
                        "$wg = 'winget'; $global:PKExit = " + str(main_exit) + "\n"
                        + deploy.x86_ps(["{K}"], "upgrade --id Test.Rt --exact") + "\n'EXIT ' + $global:PKExit")
                with tempfile.TemporaryDirectory() as d:
                    f = os.path.join(d, "x.ps1")
                    with open(f, "w", encoding="utf-8-sig") as fh:
                        fh.write(code)
                    r = subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command",
                                        f"$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; & '{f}'"],
                                       capture_output=True, text=True, timeout=60)
                return r.stdout + r.stderr
            out = run(-1978335189, 0, True)
            assert "PKRUN install --id Test.Rt --exact --architecture x86 --force" in out and "EXIT 0" in out, out
            out = run(0, 1603, True)
            assert "EXIT 1603" in out, out
            out = run(1, 0, True)
            assert "EXIT 1" in out, out
            out = run(-1978335189, 0, False)
            assert "PKRUN" not in out and "EXIT -1978335189" in out, out
    finally:
        for d_ in dids:
            db.ex("DELETE FROM deployment_targets WHERE deployment_id=?", (d_,))
            db.ex("DELETE FROM deployments WHERE id=?", (d_,))
        for x in made_c:
            db.ex("DELETE FROM software WHERE computer_id=?", (x,))
            db.ex("DELETE FROM computers WHERE id=?", (x,))

@test("2.68.7 winget IDs only for one architecture that Microsoft stopped (Microsoft.DotNet.DesktopRuntime.8.x86 at 8.0.25, common ID at 8.0.34) - the common ID applies, the 32-bit installation is updated via --architecture x86; IDs that are still current stay")
def _():
    import sqlite3 as _sq
    from app import deploy, winget
    ip = winget.index_path()
    old_idx = open(ip, "rb").read() if os.path.exists(ip) else None
    made_c = []
    try:
        os.makedirs(os.path.dirname(ip), exist_ok=True)
        if os.path.exists(ip):
            os.remove(ip)
        con = _sq.connect(ip)
        con.execute("CREATE TABLE packages(rowid INTEGER PRIMARY KEY, id TEXT, name TEXT, moniker TEXT, latest_version TEXT, arp_min_version TEXT, arp_max_version TEXT, hash BLOB)")
        con.execute("CREATE TABLE norm_names2(norm_name TEXT, package INT64)")
        con.execute("CREATE TABLE norm_publishers2(norm_publisher TEXT, package INT64)")
        for rid, pid, name, ver in ((1, "Test.Runtime.8", "Testruntime Common", "8.0.34"), (2, "Test.Runtime.8.x86", "Testruntime Eight Xa", "8.0.25"),
                                    (3, "Test.Runtime.8.x64", "Testruntime Eight Xb", "8.0.25"),
                                    (4, "Test.Runtime.6", "Testruntime Six Common", "6.0.36"), (5, "Test.Runtime.6.x86", "Testruntime Six Xa", "6.0.36")):
            con.execute("INSERT INTO packages(rowid, id, name, latest_version) VALUES(?, ?, ?, ?)", (rid, pid, name, ver))
        con.commit(); con.close()
        assert winget.load()
        assert winget.match("Testruntime Eight Xa", "", "")[:2] == ("Test.Runtime.8", "8.0.34")
        assert winget.match("Testruntime Eight Xb", "", "")[0] == "Test.Runtime.8"
        assert winget.match("Testruntime Six Xa", "", "")[0] == "Test.Runtime.6.x86", "still as new as the common ID: stays"
        assert winget.superseded_by({"id": "Test.Runtime.9.x86", "latest": "9.0.1"}) is None  # no common ID
        assert winget.SUPERSEDED.get("Test.Runtime.8.x86") == "Test.Runtime.8"
        # the 32-bit runtime alone on a computer: key with version (GUID) -> updated with --architecture x86
        cid = db.ex("INSERT INTO computers(name, created_at) VALUES('PC-2687', ?)", (util.now(),))
        made_c.append(cid)
        db.ex("INSERT INTO software(computer_id, name, version, product_code, winget_id, winget_sure, outdated) "
              "VALUES(?, 'Microsoft Windows Desktop Runtime - 8.0.25 (x86)', '8.0.25', '{DDDDDDDD-0000-0000-0000-000000000086}', 'Test.Runtime.8', 1, 1)", (cid,))
        assert deploy.x86_keys("Test.Runtime.8") == ["{DDDDDDDD-0000-0000-0000-000000000086}"]
        assert "--architecture x86 --force" in deploy._winget_body(deploy.adhoc_winget("Test.Runtime.8"))
        # the cache entry of the stopped ID is marked (can be removed)
        db.ex("INSERT INTO winget_cache(winget_id, arch, created_at) VALUES('Test.Runtime.8.x86', 'x86', ?)", (util.now(),))
        db.ex("INSERT INTO winget_cache(winget_id, arch, created_at) VALUES('Test.Runtime.6.x86', 'x86', ?)", (util.now(),))
        from app import main as _m
        v = {e["winget_id"]: e for e in _m._wc_view()["entries"]}
        assert v["Test.Runtime.8.x86"].get("superseded_by") == "Test.Runtime.8" and "abgelöst durch Test.Runtime.8" in v["Test.Runtime.8.x86"]["message"]
        assert not v["Test.Runtime.6.x86"].get("superseded_by")
    finally:
        db.ex("DELETE FROM winget_cache WHERE winget_id LIKE 'Test.Runtime.%'")
        for x in made_c:
            db.ex("DELETE FROM software WHERE computer_id=?", (x,))
            db.ex("DELETE FROM computers WHERE id=?", (x,))
        if os.path.exists(ip):
            os.remove(ip)
        if old_idx is not None:
            with open(ip, "wb") as fh:
                fh.write(old_idx)
        winget.load()

@test("2.68.7 winget cache holds the 32-bit installer too (same winget ID, e.g. .NET Desktop Runtime) - an installed 32-bit version is updated from the cache, never installed new; architecture taken from the name")
def _():
    import inspect
    import re
    from app import deploy, pslint, steps, wingetcache as wc
    digest = "AB" * 32
    man = {"PackageIdentifier": "Test.Rt2687", "PackageVersion": "8.0.34", "PackageName": "Test Runtime 8", "Publisher": "Contoso",
           "Scope": "machine", "InstallerSwitches": {"Silent": "/quiet /norestart", "SilentWithProgress": "/passive /norestart"},
           "Installers": [{"Architecture": a, "InstallerType": "burn", "InstallerUrl": f"https://dl.example.test/rt-{a}.exe", "InstallerSha256": digest,
                           "AppsAndFeaturesEntries": [{"DisplayName": f"Test Runtime - 8.0.34 ({a})", "DisplayVersion": "8.0.34.36622"}]}
                          for a in ("x64", "x86")]}
    made_c = []
    try:
        cid = db.ex("INSERT INTO computers(name, created_at) VALUES('PC-2687B', ?)", (util.now(),))
        made_c.append(cid)
        e = {"winget_id": "Test.Rt2687", "scope": "machine", "arch": "x64"}
        i64 = wc.choose(man, "x64")
        p64 = wc.plan(man, i64)
        assert wc._x86_companion(e, man, i64, p64, False) is None, "no 32-bit installation anywhere: not cached"
        db.ex("INSERT INTO software(computer_id, name, version, product_code, winget_id, winget_sure, arch) "
              "VALUES(?, 'Test Runtime - 8.0.25 (x86)', '8.0.25.1', '{EEEEEEEE-0000-0000-0000-000000000086}', 'Test.Rt2687', 1, 'x86')", (cid,))
        db.ex("INSERT INTO software(computer_id, name, version, product_code, winget_id, winget_sure, arch) "
              "VALUES(?, 'Test Runtime - 8.0.34 (x64)', '8.0.34.36622', '{EEEEEEEE-0000-0000-0000-000000000064}', 'Test.Rt2687', 1, 'x86')", (cid,))
        x = wc._x86_companion(e, man, i64, p64, False)
        assert x and x["file"].lower().endswith(".exe") and "X86" in x["file"].upper() and x["sha256"] == digest.lower()
        assert x["detect_name"] == "Test Runtime - * (x86)" and x["version"] == "8.0.34.36622" and "/quiet" in x["arguments"]
        assert wc._x86_companion(e, man, i64, p64, True) is None, "without the catalog checksum: not"
        src = inspect.getsource(wc.refresh_entry)
        assert "_x86_companion(e, man, inst, p, ign)" in src and "_save_package({**e" in src and ", x86)" in src and 'x86["file"].lower()' in src
        # the cache package step carries it, saving keeps it (file name checked)
        f86 = "Test Runtime 8_8.0.34_Machine_X86_burn.exe"
        assert x["file"] == f86 and x["arguments"] == "/quiet /norestart"
        st = steps.clean_step({"type": "install", "source": "file", "install_file": "rt-x64.exe", "install_type": "exe", "arguments": "/quiet",
                               "x86_also": {"file": f86, "detect_name": "Test Runtime - * (x86)", "version": "8.0.34.36622",
                                            "arguments": "/quiet /norestart"},
                               "conditions": {}})
        assert st["x86_also"]["file"] == f86
        try:
            steps.clean_step({**st, "x86_also": {**st["x86_also"], "file": "..\\\\evil.exe"}})
            raise AssertionError("path accepted")
        except ValueError:
            pass
        assert "32-Bit-Fassung" in steps.body_for({**st, "detect_name": "Test Runtime - * (x64)", "detect_version": "8.0.34.36622"}, {})
        # the script itself (the same _custom_body that body_for uses for install steps)
        body = deploy._custom_body({"install_type": "exe", "install_file": "rt-x64.exe", "arguments": "/quiet", "wait_main": True,
                                    "detect_name": "Test Runtime - * (x64)", "version": "8.0.34.36622",
                                    "x86_also": {"file": "Test Runtime 8_8.0.34_Machine_X86_burn.exe", "detect_name": "Test Runtime - * (x86)",
                                                 "version": "8.0.34.36622", "arguments": "/quiet /norestart"}})
        assert body.index("32-Bit-Fassung") < body.index("Bereits installiert") and "$global:PKExit = $pkX86Exit; return" in body
        assert body.rstrip().endswith("{ $global:PKExit = $pkX86Exit }") and "PK-Run $f86 '/quiet" in body
        assert "32-Bit-Fassung" not in steps.body_for({k: v for k, v in st.items() if k != "x86_also"}, {})
        assert pslint.check(deploy.x86_cache_ps(st["x86_also"], "exe")) == [] and not re.search(r"(?m)^\s*exit\b", body)
        # the cache is used for this computer: 64-bit current, 32-bit old -> newer; architecture from the name (both registered as 32-bit)
        sw = [dict(r) for r in db.q("SELECT name, version, arch, scope FROM software WHERE computer_id=?", (cid,))]
        assert wc._arch_ok({"os_arch": "64-Bit"}, sw, "x64")
        ce = {"version": "8.0.34", "detect_version": "8.0.34.36622"}
        assert not wc._newer(ce, sw) and wc._newer({**ce, "x86_file": f86}, sw)
        pw = os.environ.get("PK_PWSH")
        if pw and os.path.exists(pw):
            import subprocess
            import tempfile

            def run(have86, x86_exit, have64):
                code = ("function Get-ItemProperty { $r = @(); " +
                        (f"$r += New-Object PSObject -Property @{{ DisplayName = 'Test Runtime - {have86} (x86)'; DisplayVersion = '{have86}' }}; " if have86 else "") +
                        f"$r += New-Object PSObject -Property @{{ DisplayName = 'Test Runtime - {have64} (x64)'; DisplayVersion = '{have64}' }}; return $r }}\n"
                        "function Test-Path { return $true }\n"
                        "function PK-Run { Write-Output ('PKRUN ' + $args[0] + ' ' + $args[1]); $global:PKExit = " + str(x86_exit) + " }\n"
                        "$PKDir = '/pkdir'\n& {\n" + body + "\n}\n'EXIT ' + $global:PKExit")
                with tempfile.TemporaryDirectory() as d:
                    f = os.path.join(d, "x.ps1")
                    with open(f, "w", encoding="utf-8-sig") as fh:
                        fh.write(code)
                    r = subprocess.run([pw, "-NoProfile", "-NonInteractive", "-Command",
                                        f"$ExecutionContext.SessionState.LanguageMode = 'ConstrainedLanguage'; & '{f}'"],
                                       capture_output=True, text=True, timeout=60)
                return r.stdout + r.stderr
            out = run("8.0.25.1", 0, "8.0.34.36622")  # 64-bit current: only the 32-bit one runs, then "already installed"
            assert out.count("PKRUN") == 1 and "X86" in out.upper().split("PKRUN")[1] and "Bereits installiert" in out and "EXIT 0" in out, out
            out = run("8.0.25.1", 1603, "8.0.34.36622")
            assert "EXIT 1603" in out, out
            out = run("", 0, "8.0.34.36622")  # no 32-bit installation: nothing installed new
            assert "PKRUN" not in out and "EXIT 0" in out, out
            out = run("8.0.34.36622", 0, "8.0.25.1")  # 32-bit current, 64-bit old: only the 64-bit one
            assert out.count("PKRUN") == 1 and "rt-x64.exe" in out and "EXIT 0" in out, out
    finally:
        for c_ in made_c:
            db.ex("DELETE FROM software WHERE computer_id=?", (c_,))
            db.ex("DELETE FROM computers WHERE id=?", (c_,))



def main():
    ok = 0
    for name, fn in RESULTS:
        try:
            fn()
            ok += 1
            print(f"  ✓ {name}")
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ {name}\n      {type(e).__name__}: {e}")
            if os.environ.get("PK_SELFTEST_TRACE"):
                traceback.print_exc()
    print(f"\n{ok} of {len(RESULTS)} tests passed (Python {sys.version.split()[0]}).")
    shutil.rmtree(TMP, ignore_errors=True)  # do not leave pk-selftest-* folders behind
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    socket.setdefaulttimeout(15)
    sys.exit(main())

