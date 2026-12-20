"""2.68.19: update lock - a postponed update is put on the computer and installed there at the next start.

A program that is practically always open (e.g. a VPN client on a notebook that works in the VPN all day) would never
be updated by the update lock (inuse.py). POCKET KNIFE has no agent. So at the first postponement it copies everything
the package needs into C:\\Windows\\Temp\\PocketKnife\\Bereit\\<token> (only SYSTEM and administrators, like the
working folder) and registers a one-time scheduled task "at system start" as SYSTEM. At the next start - before the
VPN and before anybody logs on - the task runs the steps locally, writes the result and removes itself. POCKET KNIFE
collects the result at the next contact (heartbeat, computer comes online), records it in the deployment and cleans up.

Rules against conflicts:
- Only one installs. While something lies ready, POCKET KNIFE starts no own installation of this program on this
  computer. If the program is closed in the meantime, POCKET KNIFE first removes the task and the files (unless the
  task is running or has a result) and then installs live as usual - never both.
- A new version while the old one waits: the files are replaced (never next to each other).
- The task checks the files against a hash list before it runs; changed or extra files -> nothing runs.
- Detection in the install step: same or newer version installed -> "Bereits installiert", no downgrade.
- The task never runs twice (IgnoreNew, result file) and waits for other installations of POCKET KNIFE.

Not staged (stays postponed as before): steps that need POCKET KNIFE or a user while running (uninstall, nested
packages, messages, logoff), steps as the logged-on user or the service account, winget steps not in the winget cache
(no network at start), packages with "beim nächsten Start installieren" switched off, too little free space.

No clutter on the computers: one folder per program and computer (a new version replaces the old one), collected
results are removed, the scan removes folders older than MAX_DAYS and unknown leftovers, tasks without a folder.
"""
import hashlib
import json
import re
import secrets
import threading

from . import db, pklog, util

ROOT = "C:\\Windows\\Temp\\PocketKnife\\Bereit"
TASK_PATH = "\\POCKETKNIFE\\Bereit\\"
MAX_DAYS = 30            # the scan removes ready folders older than this (also in SCAN_END)
MIN_FREE_MB = 2048       # at least this much free on C: (plus the size of the package) - otherwise nothing is put there
CHECK_MINUTES = 30       # look for a result at most this often per computer (besides "came online")
STAGING_STALE_MIN = 120  # a "staging" entry older than this was interrupted -> removed
OK_TYPES = ("install", "command", "powershell", "filecopy", "registry")
STATS = {"staged": 0, "replaced": 0, "kept": 0, "not_stageable": 0, "stage_errors": 0, "collected_ok": 0,
         "collected_failed": 0, "tampered": 0, "withdrawn": 0, "removed": 0, "gone": 0}
REASONS: dict[str, int] = {}   # why not staged (counts, for the diagnostic package)
_lock = threading.Lock()


def _count(k, n=1):
    with _lock:
        STATS[k] = STATS.get(k, 0) + n


def _why(reason):
    key = re.sub(r"„[^“]*“", "„…“", reason)[:120]
    with _lock:
        REASONS[key] = REASONS.get(key, 0) + 1


def enabled():
    return bool(db.setting("inuse_stage"))


def ticket(cid, sid, key):
    return db.q1("SELECT * FROM staged WHERE computer_id=? AND schedule_id=? AND prog=?", (cid, sid, key))


def folder(token):
    return f"{ROOT}\\{token}"


def task_name(token):
    return f"PKB_{token}"


# --- Plan: which steps run locally ------------------------------------------------------------------------------
def plan(p, c, runner):
    """(items, reboot, "") or (None, False, reason). items: per step {"title", "body", "copy", "codes", "ps", "stop"}.
    copy: None | ("folder", folder) | ("file", folder, file) | ("payload_dir", src) | ("payload_file", parent, file)."""
    from . import steps
    if (p or {}).get("in_use_stage") == 0:
        return None, False, "im Paket abgeschaltet"
    if p.get("composite"):
        return None, False, "mehrere Pakete in einer Bereitstellung"
    pkg = steps.normalize(p)
    ok, why = runner.check(pkg["conditions"])
    if not ok:
        return None, False, f"Paket-Bedingung: {why}"
    items, reboot = [], (pkg.get("reboot") == "always")
    for phase in ("pre", "main", "post"):
        for st in pkg["steps"][phase]:
            if not st.get("enabled", True):
                continue
            t = st.get("type")
            if t == "scan":
                continue   # POCKET KNIFE scans after collecting the result
            if t == "reboot":
                reboot = True
                continue
            if t == "sleep":
                items.append({"title": steps.step_title(st), "body": f"Start-Sleep -Seconds {int(st.get('seconds') or 0)}\n",
                              "copy": None, "codes": [0], "ps": False, "stop": False})
                continue
            if t not in OK_TYPES:
                return None, False, f"Schritt „{steps.step_title(st)}“ braucht POCKET KNIFE während der Ausführung"
            ok, why = runner.check(st.get("conditions") or steps.default_conditions())
            if not ok:
                continue   # condition not met: the step would be skipped anyway
            st2, state, why = runner.prepare(st, pkg)
            if state == "skipped":
                continue
            if state:
                return None, False, why
            st = st2
            if st["type"] == "install" and st.get("source") == "winget":
                return None, False, f"„{steps.step_title(st)}“ liegt nicht im winget-Cache (beim Start gibt es oft kein Netz)"
            if steps.effective_run_as(st, pkg)[0] != "system":
                return None, False, f"„{steps.step_title(st)}“ läuft nicht als SYSTEM"
            copy: tuple | None = None
            if st["type"] == "install" and st.get("source") == "file":
                if st.get("copy_folder", True) and (st.get("folder") or "").strip("\\/"):
                    copy = ("folder", st.get("folder") or "")
                else:
                    copy = ("file", st.get("folder") or "", st["install_file"])
            elif st["type"] == "filecopy":
                from . import remote
                kind = remote.repo_stat(st["source"])
                if kind is None:
                    return None, False, f"Quelle im Repository nicht gefunden: {st['source']}"
                if kind == "dir":
                    copy = ("payload_dir", st["source"])
                else:
                    parent, _, fn = st["source"].replace("/", "\\").rpartition("\\")
                    copy = ("payload_file", parent, fn)
            codes = sorted({int(x) for x in (st.get("success_codes") or "0").split(",") if re.match(r"^-?\d+$", x.strip())} or {0})
            items.append({"title": steps.step_title(st), "body": steps.body_for(st, pkg), "copy": copy, "codes": codes,
                          "ps": st["type"] == "powershell" and not st.get("ignore_errors"),
                          "stop": st.get("on_error", "stop") == "stop"})
    if not items:
        return None, False, "nichts lokal auszuführen"
    return items, reboot, ""


def fingerprint(items, reboot):
    raw = json.dumps([[i["title"], i["body"], i["copy"], i["codes"], i["ps"], i["stop"]] for i in items] + [reboot],
                     sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# --- Scripts on the client ----------------------------------------------------------------------------------------
def step_wrapper(token, i, body):
    from . import remote
    d = f"{folder(token)}\\s{i}"
    return remote.WRAPPER.replace("__DIR__", d.replace("'", "''")).replace("__BODY__", body)


def master_script(token, items, manifest):
    """The script of the start task (Constrained-Language-safe: cmdlets only, no exit, no .NET on non-core types)."""
    b = folder(token)
    exe = "$env:SystemRoot + '\\System32\\WindowsPowerShell\\v1.0\\powershell.exe'"
    man = ",\n  ".join(util.psq(f"{rel}|{h}") for rel, h in manifest) or "''"
    lines = [f"""$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$PKB = {util.psq(b)}
$PKRes = Join-Path $PKB 'pk_result.txt'
$PKOwn = {util.psq(task_name(token))}
if (Test-Path -LiteralPath $PKRes) {{ return }}
{util.PS_TASKS}
# interrupted before (switched off during the installation): do not run half of it again - POCKET KNIFE decides
if (Test-Path -LiteralPath (Join-Path $PKB 'pk_start.txt')) {{
  Set-Content -LiteralPath $PKRes -Value 'INTERRUPTED' -Encoding UTF8
  PK-TaskRemove $PKOwn {util.psq(TASK_PATH)}
  return
}}
# 1) the files must be exactly the ones POCKET KNIFE put here (hash list) - otherwise nothing runs
$pkMan = @(
  {man}
)
$pkBad = ''
$pkKnown = @{{}}
foreach ($pkL in $pkMan) {{
  if (-not $pkL) {{ continue }}
  $pkP = $pkL -split '\\|'
  $pkKnown[$pkP[0].ToLower()] = 1
  $pkF = Join-Path $PKB $pkP[0]
  $pkH = Get-FileHash -LiteralPath $pkF -Algorithm SHA256 -ErrorAction SilentlyContinue
  if (-not $pkH -or $pkH.Hash -ne $pkP[1]) {{ $pkBad = $pkP[0]; break }}
}}
if (-not $pkBad) {{
  foreach ($pkX in @(Get-ChildItem -LiteralPath $PKB -Recurse -File -Force -ErrorAction SilentlyContinue)) {{
    $pkR = $pkX.FullName.Substring($PKB.Length + 1).ToLower()
    if ($pkR -in @('pk_run.ps1', 'pk_result.txt', 'pk_start.txt')) {{ continue }}
    if (-not $pkKnown.ContainsKey($pkR)) {{ $pkBad = $pkR; break }}
  }}
}}
if ($pkBad) {{
  Set-Content -LiteralPath $PKRes -Value ('TAMPER:' + $pkBad) -Encoding UTF8
  PK-TaskRemove $PKOwn {util.psq(TASK_PATH)}
  return
}}
# 2) never at the same time as another installation of POCKET KNIFE (at most 30 minutes waiting)
$pkLock = Join-Path {util.psq(ROOT)} 'pk_lock.txt'
for ($pkW = 0; $pkW -lt 90; $pkW++) {{
  $pkBusy = @(PK-TaskList '\\POCKETKNIFE\\' | Where-Object {{ (PK-TaskState $_) -eq 'Running' }}).Count -gt 0
  if (-not $pkBusy -and (Test-Path -LiteralPath $pkLock)) {{
    $pkLi = Get-Item -LiteralPath $pkLock -Force -ErrorAction SilentlyContinue
    $pkBusy = $pkLi -and $pkLi.LastWriteTime -gt (Get-Date).AddHours(-3)
  }}
  if (-not $pkBusy) {{ break }}
  Start-Sleep -Seconds 20
}}
Set-Content -LiteralPath $pkLock -Value $PKOwn -Encoding Ascii
Set-Content -LiteralPath (Join-Path $PKB 'pk_start.txt') -Value ((Get-Date).ToString('s')) -Encoding Ascii
# 3) the steps, in the order of the package
$pkOut = @()
$pkFailed = $false
$pkExe = {exe}
"""]
    for i, it in enumerate(items, 1):
        codes = ", ".join(str(x) for x in it["codes"])
        lines.append(f"""# step {i}: {re.sub(r'[^A-Za-z0-9 ._()-]', '_', it['title'])[:80]}
$pkS = Join-Path $PKB 's{i}'
if ($pkFailed) {{ $pkOut += 'STEP:{i}:NOTRUN:' }} else {{
  $pkRunF = Join-Path $pkS 'pk_run.ps1'
  $pkArg = {util.ps_start_expr('$pkRunF')}
  # wait for this PowerShell only (the wrapper itself waits for the installer like a normal run) - Start-Process -Wait
  # would also wait for programs an installer leaves running
  $pkP = Start-Process -FilePath $pkExe -ArgumentList $pkArg -WorkingDirectory $pkS -PassThru -WindowStyle Hidden
  if ($pkP) {{ Wait-Process -Id $pkP.Id -ErrorAction SilentlyContinue }}
  $pkC = 1
  $pkEf = Join-Path $pkS 'pk_exit.txt'
  if (Test-Path -LiteralPath $pkEf) {{ $pkT = ('' + (Get-Content -LiteralPath $pkEf -Raw)).Trim(); if ($pkT -match '^-?\\d{{1,10}}$') {{ $pkC = [int64]$pkT }} }}
  $pkOk = @({codes}) -contains $pkC
""" + ("""  if ($pkOk -and $pkC -eq 0) {
    $pkLg = Join-Path $pkS 'pk_output.log'
    if ((Test-Path -LiteralPath $pkLg) -and (Select-String -LiteralPath $pkLg -Pattern '^PK_PSERR:' -Quiet)) { $pkOk = $false }
  }
""" if it["ps"] else "") + f"""  $pkOut += ('STEP:{i}:' + $pkC + ':' + $(if ($pkOk) {{ 'OK' }} else {{ 'FAIL' }}))
  if (-not $pkOk -and {'$true' if it['stop'] else '$false'}) {{ $pkFailed = $true }}
  # the installation files are no longer needed - only the log and the exit code stay for POCKET KNIFE
  Get-ChildItem -LiteralPath $pkS -Recurse -File -Force -ErrorAction SilentlyContinue |
    Where-Object {{ $_.Name -notin @('pk_output.log', 'pk_exit.txt') }} | Remove-Item -Force -ErrorAction SilentlyContinue
}}
""")
    lines.append(f"""$pkOut += ('END:' + (Get-Date).ToString('s'))
Set-Content -LiteralPath $PKRes -Value $pkOut -Encoding UTF8
Remove-Item -LiteralPath $pkLock -Force -ErrorAction SilentlyContinue
PK-TaskRemove $PKOwn {util.psq(TASK_PATH)}
""")
    return "".join(lines)


def task_xml(token, minutes, logon=False):
    """Start task: at system start (and, with Windows fast startup on, also at logon), SYSTEM, never twice."""
    def x(s):
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    f = f"{folder(token)}\\pk_run.ps1"
    # like every run of POCKET KNIFE: as a file first; refused by the execution policy -> its content is loaded
    q = util.PS_START_PARTS
    arg = f"{util.PS_FLAGS} {q[0]}{f}{q[1]}{f}{q[2]}"
    trig = "<BootTrigger><Enabled>true</Enabled><Delay>PT1M</Delay></BootTrigger>"
    if logon:
        trig += "<LogonTrigger><Enabled>true</Enabled><Delay>PT1M</Delay></LogonTrigger>"
    return ('<?xml version="1.0" encoding="UTF-16"?><Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
            "<RegistrationInfo><Description>POCKET KNIFE: zurückgestelltes Update beim Start installieren</Description></RegistrationInfo>"
            f"<Triggers>{trig}</Triggers>"
            '<Principals><Principal id="Author"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>'
            "<Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>"
            "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable>"
            f"<ExecutionTimeLimit>PT{int(minutes)}M</ExecutionTimeLimit><Enabled>true</Enabled></Settings>"
            '<Actions Context="Author"><Exec><Command>%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe</Command>'
            f"<Arguments>{x(arg)}</Arguments><WorkingDirectory>{x(folder(token))}</WorkingDirectory></Exec></Actions></Task>")


FREE_PS = r"""$pkD = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='C:'" -ErrorAction SilentlyContinue
'PK_FREE:' + [int64]($pkD.FreeSpace / 1MB)
"""

PREPARE_PS = r"""$b = '__DIR__'
New-Item -ItemType Directory -Path $b -Force | Out-Null
__STEPS__
# no stop on error (event 4100): checked afterwards - every step script must be there
$pkMiss = @(Get-ChildItem -LiteralPath $b -Directory -Force -ErrorAction SilentlyContinue | Where-Object {
  $_.Name -match '^s\d+$' -and -not (Test-Path -LiteralPath (Join-Path $_.FullName 'pk_run.ps1')) }).Count
if ($pkMiss -eq 0 -and (Test-Path -LiteralPath $b)) { 'PK_PREPARED' } else { 'PK_PREPAREFAIL:' + $pkMiss }
"""

HASH_PS = r"""$b = '__DIR__'
$pkN = 0; $pkSz = 0
foreach ($pkX in @(Get-ChildItem -LiteralPath $b -Recurse -File -Force -ErrorAction SilentlyContinue)) {
  $pkH = Get-FileHash -LiteralPath $pkX.FullName -Algorithm SHA256 -ErrorAction SilentlyContinue
  if ($pkH) { 'PK_H:' + $pkX.FullName.Substring($b.Length + 1) + '|' + $pkH.Hash; $pkN++; $pkSz += $pkX.Length }
}
'PK_SIZE:' + $pkN + ':' + $pkSz
"""

REGISTER_PS = r"""$b = '__DIR__'
Set-Content -LiteralPath (Join-Path $b 'pk_run.ps1') -Value __MASTER__ -Encoding UTF8 -NoNewline
__PSTASKS__
if (Test-Path -LiteralPath (Join-Path $b 'pk_run.ps1')) {
  try { PK-TaskRegister '__TASK__' '__TPATH__' __XML__ } catch { 'PK_REGFAIL:' + $_.Exception.Message }
}
if (@(PK-TaskList '__TPATH__' '__TASK__').Count -gt 0) { 'PK_STAGED' }
"""

STATE_PS = r"""$b = '__DIR__'
__PSTASKS__
$pkT = @(PK-TaskList '__TPATH__' '__TASK__')
$pkR = Join-Path $b 'pk_result.txt'
if (-not (Test-Path -LiteralPath $b)) { if ($pkT.Count -gt 0) { $pkT | Remove-CimInstance -ErrorAction SilentlyContinue }; 'PK_GONE'; return }
if (Test-Path -LiteralPath $pkR) {
  'PK_RESULT'
  Get-Content -LiteralPath $pkR
  foreach ($pkS in @(Get-ChildItem -LiteralPath $b -Directory -Force -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '^s\d+$' })) {
    $pkLg = Join-Path $pkS.FullName 'pk_output.log'
    if (Test-Path -LiteralPath $pkLg) { '---PKSTEP:' + $pkS.Name.Substring(1); Get-Content -LiteralPath $pkLg -Encoding UTF8 }
  }
  return
}
if ($pkT.Count -gt 0 -and (PK-TaskState $pkT[0]) -eq 'Running') { 'PK_RUNNING'; return }
# started, not running any more, no result: interrupted (switched off, time limit) - never run half of it again
if (Test-Path -LiteralPath (Join-Path $b 'pk_start.txt')) { 'PK_RESULT'; 'INTERRUPTED'; return }
if ($pkT.Count -eq 0) { 'PK_NOTASK'; return }
'PK_WAITING'
"""

REMOVE_PS = r"""$b = '__DIR__'
__PSTASKS__
$pkT = @(PK-TaskList '__TPATH__' '__TASK__')
if ($pkT.Count -gt 0 -and (PK-TaskState $pkT[0]) -eq 'Running') { 'PK_RUNNING'; return }
foreach ($pkX in $pkT) { $pkX | Remove-CimInstance -ErrorAction SilentlyContinue }
if (Test-Path -LiteralPath $b) { & cmd.exe /c rmdir /s /q "$b" 2>$null }
if (Test-Path -LiteralPath $b) { 'PK_LEFT'; return }
'PK_REMOVED'
"""


def _fill(script, token):
    return (script.replace("__PSTASKS__", util.PS_TASKS).replace("__DIR__", folder(token))
            .replace("__TASK__", task_name(token)).replace("__TPATH__", TASK_PATH))


# --- Staging ----------------------------------------------------------------------------------------------------
def stage(c, d, p, tid, key, label, runner, ps=None):
    """Puts the package on the computer. Returns (True, note) or (False, reason). Never raises."""
    from . import remote
    ps = ps or remote.ps
    host = c.get("dns_name") or c.get("name")
    try:
        items, reboot, why = plan(p, c, runner)
    except Exception as e:  # noqa: BLE001
        items, reboot, why = None, False, f"nicht planbar: {str(e)[:200]}"
    if not items:
        _count("not_stageable")
        _why(why)
        return False, why
    fp = fingerprint(items, reboot)
    old = ticket(c["id"], d["schedule_id"], key)
    if old and old["fingerprint"] == fp and old["state"] == "ready":
        db.ex("UPDATE staged SET deployment_id=?, target_id=?, updated=?, label=? WHERE id=?",
              (d["id"], tid, util.now(), label[:300], old["id"]))
        _count("kept")
        return True, "liegt schon bereit"
    if old:
        res = remove(old, ps=ps)
        if res == "running":
            return True, "Installation läuft gerade auf dem Computer"
        if res != "removed":
            return False, "alte Ablage nicht entfernbar"
        _count("replaced")
    token = secrets.token_hex(6)
    now = util.now()
    sid = db.ex("INSERT INTO staged(computer_id, schedule_id, prog, deployment_id, target_id, token, fingerprint, label, "
                "state, created, updated) VALUES(?,?,?,?,?,?,?,?,'staging',?,?)",
                (c["id"], d["schedule_id"], key, d["id"], tid, token, fp, label[:300], now, now))
    try:
        out, _e, _x = ps(host, FREE_PS, timeout=120)
        m = re.search(r"PK_FREE:(\d+)", out or "")
        if m and int(m.group(1)) < MIN_FREE_MB:
            raise _NoSpace(f"zu wenig Platz auf C: ({int(m.group(1))} MB frei)")
        remote.secure_workdir(host)
        rel = f"Bereit\\{token}"
        for i, it in enumerate(items, 1):
            cp = it["copy"]
            if not cp:
                continue
            if cp[0] == "folder":
                remote.copy_package(cp[1], host, f"{rel}\\s{i}")
            elif cp[0] == "file":
                remote.copy_package(cp[1], host, f"{rel}\\s{i}", single_file=cp[2])
            elif cp[0] == "payload_dir":
                remote.copy_package(cp[1], host, f"{rel}\\s{i}\\payload")
            else:
                remote.copy_package(cp[1], host, f"{rel}\\s{i}\\payload", single_file=cp[2])
        st_ps = "\n".join(
            f"New-Item -ItemType Directory -Path (Join-Path $b 's{i}') -Force | Out-Null\n"
            f"Set-Content -LiteralPath (Join-Path $b 's{i}\\pk_run.ps1') -Value {util.psq(step_wrapper(token, i, it['body']))} "
            "-Encoding UTF8 -NoNewline" for i, it in enumerate(items, 1))
        out, err, _x = ps(host, _fill(PREPARE_PS, token).replace("__STEPS__", st_ps, 1))
        if "PK_PREPARED" not in (out or ""):
            raise remote.RemoteError("Ablage nicht vorbereitet: " + (err or out or "").strip()[:300])
        out, err, _x = ps(host, _fill(HASH_PS, token), timeout=600)
        man = re.findall(r"^PK_H:(.+)\|([0-9A-Fa-f]{64})\s*$", out or "", re.M)
        size = re.search(r"PK_SIZE:(\d+):(\d+)", out or "")
        if not man or not size:
            raise remote.RemoteError("Prüfsummen nicht ermittelt: " + (err or out or "").strip()[:300])
        minutes = sum(max(5, int(db.setting("deploy_timeout_minutes") or 60)) for _ in items) + 40
        fast = bool(json.loads(c.get("extra") or "{}").get("fast_startup")) if isinstance(c.get("extra"), str) else False
        reg = (_fill(REGISTER_PS, token).replace("__XML__", util.psq(task_xml(token, minutes, logon=fast)), 1)
               .replace("__MASTER__", util.psq(master_script(token, items, man)), 1))
        out, err, _x = ps(host, reg)
        if "PK_STAGED" not in (out or ""):
            raise remote.RemoteError("Startaufgabe nicht angelegt: " + (err or out or "").strip()[:300])
        db.ex("UPDATE staged SET state='ready', files=?, bytes=?, updated=?, note=? WHERE id=?",
              (int(size.group(1)), int(size.group(2)), util.now(), "Schnellstart an – auch bei der Anmeldung" if fast else None, sid))
        _count("staged")
        pklog.info("deploy", f"{label} auf {c['name']}: liegt lokal bereit ({_mb(int(size.group(2)))}) – "
                             "wird beim nächsten Start installiert.", computer_id=c["id"])
        return True, "lokal bereit"
    except _NoSpace as e:
        _count("not_stageable")
        _why("zu wenig Platz auf C:")
        _drop(sid, host, token, ps)
        return False, str(e)
    except Exception as e:  # noqa: BLE001 - staging never stops the postponement itself
        _count("stage_errors")
        _drop(sid, host, token, ps)
        pklog.warn("deploy", f"{label} auf {c['name']}: nicht lokal abgelegt: {str(e)[:300]}", computer_id=c["id"])
        return False, f"nicht abgelegt: {str(e)[:200]}"


def _mb(n):
    return f"{n / 1048576:.1f} MB".replace(".", ",")


class _NoSpace(Exception):
    pass


def _drop(sid, host, token, ps):
    """Staging failed: remove what was put there; if the computer is not reachable, the sweep does it later."""
    try:
        out, _e, _x = ps(host, _fill(REMOVE_PS, token), timeout=180)
        if "PK_REMOVED" in (out or ""):
            db.ex("DELETE FROM staged WHERE id=?", (sid,))
            return
    except Exception:  # noqa: BLE001
        pass
    db.ex("UPDATE staged SET state='remove', updated=? WHERE id=?", (util.now(), sid))


# --- State on the client, results ----------------------------------------------------------------------------------
def state(t, ps=None):
    """("result", text) | ("running", "") | ("waiting", "") | ("notask", "") | ("gone", "")"""
    from . import remote
    c = db.q1("SELECT * FROM computers WHERE id=?", (t["computer_id"],))
    if not c:
        return "gone", ""
    out, _e, _x = (ps or remote.ps)(c["dns_name"] or c["name"], _fill(STATE_PS, t["token"]), timeout=180)
    out = out or ""
    db.ex("UPDATE staged SET last_check=? WHERE id=?", (util.now(), t["id"]))
    for k in ("PK_RESULT", "PK_RUNNING", "PK_WAITING", "PK_NOTASK", "PK_GONE"):
        if out.lstrip().startswith(k):
            return k[3:].lower(), out.split(k, 1)[1]
    return "unknown", out


def remove(t, ps=None):
    """Removes task and folder on the computer. "removed" | "running" | "error". The entry goes when removed."""
    from . import remote
    c = db.q1("SELECT * FROM computers WHERE id=?", (t["computer_id"],))
    if not c:
        db.ex("DELETE FROM staged WHERE id=?", (t["id"],))
        return "removed"
    try:
        out, _e, _x = (ps or remote.ps)(c["dns_name"] or c["name"], _fill(REMOVE_PS, t["token"]), timeout=180)
    except Exception:  # noqa: BLE001
        db.ex("UPDATE staged SET state='remove', updated=? WHERE id=?", (util.now(), t["id"]))
        return "error"
    if "PK_RUNNING" in (out or ""):
        return "running"
    if "PK_REMOVED" in (out or ""):
        db.ex("DELETE FROM staged WHERE id=?", (t["id"],))
        _count("removed")
        return "removed"
    db.ex("UPDATE staged SET state='remove', updated=? WHERE id=?", (util.now(), t["id"]))
    return "error"


def parse_result(text):
    """{"tamper": file|None, "steps": {i: (code, "OK"|"FAIL"|"NOTRUN")}, "logs": {i: text}, "end": bool}"""
    res: dict = {"tamper": None, "steps": {}, "logs": {}, "end": False}
    head, *parts = re.split(r"^---PKSTEP:(\d+)\s*$", text or "", flags=re.M)
    for line in head.splitlines():
        line = line.strip()
        m = re.match(r"^TAMPER:(.*)$", line)
        if m:
            res["tamper"] = m.group(1) or "?"
        m = re.match(r"^STEP:(\d+):(-?\d+|NOTRUN):(OK|FAIL|)$", line)
        if m:
            res["steps"][int(m.group(1))] = (None if m.group(2) == "NOTRUN" else int(m.group(2)),
                                              "NOTRUN" if m.group(2) == "NOTRUN" else m.group(3))
        if line.startswith("END:"):
            res["end"] = True
    for i in range(0, len(parts) - 1, 2):
        res["logs"][int(parts[i])] = parts[i + 1].strip("\n")
    return res


def finish(t, text, ps=None):
    """Result of the start task -> deployment target (success/failed), schedule history, rescan; then clean up."""
    from . import deploy, inventory, remote, schedules
    r = parse_result(text)
    tid, did = t["target_id"], t["deployment_id"]
    label = t["label"] or "Update"
    if r["tamper"]:
        _count("tampered")
        status, msg = "failed", (f"Nicht installiert – die lokal abgelegten Dateien wurden verändert ({r['tamper'][:120]}); "
                                 "POCKET KNIFE hat nichts ausgeführt")
    else:
        bad = [i for i, (_c, s) in r["steps"].items() if s == "FAIL"]
        n = len(r["steps"])
        done = len([1 for _c, s in r["steps"].values() if s == "OK"])
        if bad:
            code = r["steps"][bad[0]][0]
            status, msg = "failed", f"Beim Start lokal installiert – fehlgeschlagen (Schritt {bad[0]}, Exitcode {code})"
        elif not r["end"]:
            status, msg = "failed", ("Beim Start lokal installiert – unterbrochen (Computer währenddessen ausgeschaltet oder "
                                     "Zeitlimit) – der Zeitplan versucht es wieder")
        else:
            status = "success"
            msg = "Beim Start lokal installiert – erfolgreich" + (f" ({done} von {n} Schritten)" if n > 1 else "")
            logs = "\n".join(r["logs"].values())
            if "Bereits installiert" in logs and n == 1:
                msg = "Beim Start: bereits installiert – übersprungen"
            if re.search(r"Exitcode: (3010|1641)\b", logs):
                msg += " – Neustart erforderlich"
    _count("collected_ok" if status == "success" else "collected_failed")
    out = "\n".join(f"=== Schritt {i} ===\n{lg}" for i, lg in sorted(r["logs"].items()))
    tr = db.q1("SELECT t.*, c.name cname FROM deployment_targets t LEFT JOIN computers c ON c.id = t.computer_id WHERE t.id=?",
               (tid,)) if tid else None
    if tr and tr["status"] in ("skipped", "failed", "success") and did:
        deploy._set(tid, status=status, message=msg[:1000], output=out[-200000:], finished_at=util.now())
        try:
            if t["schedule_id"]:
                schedules.target_finished(t["schedule_id"], did, tid)
            deploy._finish_check(did)
        except Exception as e:  # noqa: BLE001
            pklog.warn("deploy", f"Ergebnis der lokalen Installation nicht übernommen: {e}", computer_id=t["computer_id"])
    lvl = pklog.info if status == "success" else pklog.warn
    lvl("deploy", f"{label} auf {(tr or {}).get('cname') or '?'}: {msg}", computer_id=t["computer_id"])
    if db.setting("rescan_after_deploy"):
        try:
            p = json.loads(db.val("SELECT package_json FROM deployments WHERE id=?", (did,)) or "{}") if did else {}
            for pid in deploy.rescan_profiles(p):
                inventory.queue_scan(t["computer_id"], None, pid, follow=True)
        except Exception:  # noqa: BLE001
            pass
    _ = remote
    remove(t, ps=ps)
    return status


def withdraw(t, ps=None):
    """The program is closed now and POCKET KNIFE wants to install live: first take the local copy back.
    "free" (removed - install live) | "running" (the start task is installing right now) | "done" (result collected)
    | "error" (not reachable/removable - better wait than install twice)."""
    try:
        st, text = state(t, ps=ps)
    except Exception:  # noqa: BLE001
        return "error"
    if st == "result":
        finish(t, text, ps=ps)
        return "done"
    if st == "running":
        return "running"
    if st == "gone":
        db.ex("DELETE FROM staged WHERE id=?", (t["id"],))
        _count("gone")
        return "free"
    res = remove(t, ps=ps)
    if res == "removed":
        _count("withdrawn")
    return {"removed": "free", "running": "running"}.get(res, "error")


_checking: set[int] = set()


def check_computers(cids=None, force=False, ps=None):
    """Results of start tasks: computers that just came online (force) or every CHECK_MINUTES; entries to remove
    (computer was not reachable); interrupted staging. Runs in the background thread of the caller."""
    now = util.now()
    lim = util.ago(minutes=CHECK_MINUTES)
    stale = util.ago(minutes=STAGING_STALE_MIN)
    db.ex("UPDATE staged SET state='remove' WHERE state='staging' AND updated < ?", (stale,))
    if not enabled():
        db.ex("UPDATE staged SET state='remove' WHERE state='ready'")  # switched off: nothing installs at the next start
    # schedule deleted in the meantime: its update must not install by itself any more
    db.ex("UPDATE staged SET state='remove' WHERE state='ready' AND schedule_id NOT IN (SELECT id FROM schedules)")
    q = """SELECT s.* FROM staged s JOIN computers c ON c.id = s.computer_id WHERE c.online=1 AND c.winrm=1
           AND (s.state='remove' OR (s.state='ready' AND (? OR s.last_check IS NULL OR s.last_check < ?)))"""
    args: list = [1 if force else 0, lim]
    if cids is not None:
        ids = sorted({int(x) for x in cids})
        if not ids:
            return 0
        q += f" AND s.computer_id IN ({','.join('?' * len(ids))})"
        args += ids
    n = 0
    for t in db.q(q, tuple(args)):
        with _lock:
            if t["id"] in _checking:
                continue
            _checking.add(t["id"])
        try:
            if t["state"] == "remove":
                remove(t, ps=ps)
                continue
            st, text = state(t, ps=ps)
            if st == "result":
                finish(t, text, ps=ps)
                n += 1
            elif st in ("gone", "notask"):
                # removed on the computer (scan after MAX_DAYS, by hand) - the update lock goes on as before
                _count("gone")
                remove(t, ps=ps)
        except Exception as e:  # noqa: BLE001
            db.ex("UPDATE staged SET last_check=? WHERE id=?", (now, t["id"]))
            pklog.warn("deploy", f"Lokal bereitliegendes Update nicht geprüft: {str(e)[:200]}", computer_id=t["computer_id"])
        finally:
            with _lock:
                _checking.discard(t["id"])
    return n


def check_async(cids=None, force=False):
    if not db.q1("SELECT 1 FROM staged LIMIT 1"):
        return
    threading.Thread(target=lambda: _safe(cids, force), name="bereit-check", daemon=True).start()


def _safe(cids, force):
    try:
        check_computers(cids, force)
    except Exception as e:  # noqa: BLE001
        pklog.warn("deploy", f"Lokal bereitliegende Updates nicht geprüft: {e}")


def for_computer(cid):
    return [dict(r) for r in db.q("SELECT label, state, bytes, files, created, updated, note FROM staged WHERE computer_id=? "
                                  "ORDER BY created", (cid,))]


def summary():
    """For the diagnostic package (counts only)."""
    rows = db.q("SELECT state, COUNT(*) n, COALESCE(SUM(bytes), 0) b, MIN(created) oldest FROM staged GROUP BY state")
    return {"by_state": {r["state"]: {"count": r["n"], "bytes": r["b"], "oldest": r["oldest"]} for r in rows},
            "stats": dict(STATS), "not_staged_reasons": dict(REASONS)}
