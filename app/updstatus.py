"""2.40: Update status for Windows and Office - per computer and as ready-made collections ("Windows Updates",
"Microsoft Office") that fill themselves from the inventory.

Principle (wish of the owner): no fixed version or channel. Every installation is compared with the latest state of
ITS OWN Windows build or Office channel:

- Windows: build + UBR from the scan (e.g. 26100.7171). Reference per build:
    * Microsoft (MSRC security update guide, CVRF): the patched build of every patch day ("FixedBuild"), fetched by
      the server once a day - optional, nothing is sent from the browser or about the computers;
    * the environment itself: the highest UBR seen on own computers, from the day it was first seen.
  A newer UBR only counts after the grace period (default 7 days after its release or first sighting) - until then
  computers that still have the previous one are "aktuell".
- Office Click-to-Run (Microsoft 365 Apps, LTSC 2024/2021, 2024/2021 retail, Visio/Project): version and update channel
  from the registry; reference = highest version of the same channel in the environment (plus grace period).
  MSI Office (2016/2019 volume licence and older) from the software list.
- Support end: Microsoft lifecycle dates (table below) - "ohne Support" always wins.

Statuses: "aktuell", "veraltet", "ohne Support", "unbekannt" (no data yet) - Office per installation, the computer
gets the worst one ("kein Office" if there is none).
"""
import datetime
import json
import re
import threading
import urllib.request

from . import db, pklog, util

STATUSES = ("aktuell", "veraltet", "ohne Support", "unbekannt")
RANK = {"ohne Support": 3, "veraltet": 2, "unbekannt": 1, "aktuell": 0}
MSRC_UPDATES = "https://api.msrc.microsoft.com/cvrf/v3.0/updates"
FIXED_RX = re.compile(r"^\s*10\.0\.(\d{4,6})\.(\d{1,6})\s*$")
MAX_DOC = 80 * 1024 * 1024
# 2.44: Microsoft's release data of the Microsoft 365 Apps / Office LTSC update channels (current build of every
# supported version per channel, release date, end of support of the version)
OFFICE_RELEASES = "https://clients.config.office.net/releases/v1.0/OfficeReleases"
OFFICE_CHANNEL_IDS = {   # channelId of the feed (also old names) -> channel name as in CHANNELS
    "current": "Current Channel", "monthly": "Current Channel", "production": "Current Channel",
    "currentpreview": "Current Channel (Preview)", "firstreleasecurrent": "Current Channel (Preview)",
    "monthlyenterprise": "Monthly Enterprise Channel",
    "semiannual": "Semi-Annual Enterprise Channel", "deferred": "Semi-Annual Enterprise Channel",
    "semiannualpreview": "Semi-Annual Enterprise Channel (Preview)", "firstreleasedeferred": "Semi-Annual Enterprise Channel (Preview)",
    "betachannel": "Beta Channel", "beta": "Beta Channel", "insiderfast": "Beta Channel",
    "perpetualvl2019": "Office 2019 Perpetual (PerpetualVL2019)",
    "perpetualvl2021": "Office LTSC 2021 (PerpetualVL2021)",
    "perpetualvl2024": "Office LTSC 2024 (PerpetualVL2024)",
}
OFFICE_VER_RX = re.compile(r"^\s*16\.0\.(\d{4,6})\.(\d{1,6})\s*$")
_lock = threading.Lock()

# --- Microsoft lifecycle (end of support; verify the newest entries once a year) ---------------------------------
# Windows 11 / 10 feature updates: (Home/Pro/Pro Education/Pro for Workstations, Enterprise/Education/IoT Enterprise)
WIN_CLIENT_END = {
    ("Windows 11", "21H2"): ("2023-10-10", "2024-10-08"),
    ("Windows 11", "22H2"): ("2024-10-08", "2025-10-14"),
    ("Windows 11", "23H2"): ("2025-11-11", "2026-11-10"),
    ("Windows 11", "24H2"): ("2026-10-13", "2027-10-12"),
    ("Windows 11", "25H2"): ("2027-10-12", "2028-10-10"),
    ("Windows 11", "26H1"): ("2028-03-14", "2029-03-13"),   # 2.68.14: only preinstalled on new devices (Arm)
    ("Windows 11", "26H2"): ("2028-10-10", "2029-10-09"),
    ("Windows 10", "22H2"): ("2025-10-14", "2025-10-14"),
}
WIN10_LAST = "2025-10-14"          # every Windows 10 feature update (non-LTSC) ended at the latest with 22H2
# 2.43: Windows 10 Extended Security Updates (commercial ESU, up to 3 years; consumer ESU = year 1 only)
ESU_END = {1: "2026-10-13", 2: "2027-10-12", 3: "2028-10-10"}
# LTSC/LTSB (EditionID EnterpriseS/IoTEnterpriseS) by build: (Enterprise LTSC, IoT Enterprise LTSC)
LTSC_END = {10240: ("2025-10-14", "2025-10-14"), 14393: ("2026-10-13", "2026-10-13"), 17763: ("2029-01-09", "2029-01-09"),
            19044: ("2027-01-12", "2032-01-13"), 26100: ("2029-10-09", "2034-10-10")}
SERVER_END = {"2008": "2020-01-14", "2012": "2023-10-10", "2016": "2027-01-12", "2019": "2029-01-09",
              "2022": "2031-10-14", "2025": "2034-10-10"}
OFFICE_END = {"2007": "2017-10-10", "2010": "2020-10-13", "2013": "2023-04-11", "2016": "2025-10-14", "2019": "2025-10-14",
              "2021": "2026-10-13", "2024": "2029-10-09"}

# Office Click-to-Run update channels (GUID in UpdateChannel/CDNBaseUrl)
CHANNELS = {
    "492350f6-3a01-4f97-b9c0-c7c6ddf67d60": "Current Channel",
    "64256afe-f5d9-4f86-8936-8840a6a4f5be": "Current Channel (Preview)",
    "55336b82-a18d-4dd6-b5f6-9e5095c314a6": "Monthly Enterprise Channel",
    "7ffbc6bf-bc32-4f92-8982-f9dd17fd3114": "Semi-Annual Enterprise Channel",
    "b8f9b850-328d-4355-9145-c59439a0c4cf": "Semi-Annual Enterprise Channel (Preview)",
    "5440fd1f-7ecb-4221-8110-145efaa6372f": "Beta Channel",
    "f2e724c1-748f-4b47-8fb8-8e0d210e9208": "Office 2019 Perpetual (PerpetualVL2019)",
    "5030841d-c919-4594-8d2d-84ae4f96e58e": "Office LTSC 2021 (PerpetualVL2021)",
    "7983bac0-e531-40cf-be00-fd24fe66619c": "Office LTSC 2024 (PerpetualVL2024)",
}
# 2.44.3: AudienceData ("Production::LTSC2024") -> channel name; and the only channel of a perpetual volume product
AUDIENCE = {"cc": "Current Channel", "ccpreview": "Current Channel (Preview)", "frcc": "Current Channel (Preview)",
            "mec": "Monthly Enterprise Channel", "dc": "Semi-Annual Enterprise Channel", "saec": "Semi-Annual Enterprise Channel",
            "frdc": "Semi-Annual Enterprise Channel (Preview)", "saecpreview": "Semi-Annual Enterprise Channel (Preview)",
            "devmain": "Beta Channel", "beta": "Beta Channel", "ltsc": "Office 2019 Perpetual (PerpetualVL2019)",
            "ltsc2019": "Office 2019 Perpetual (PerpetualVL2019)", "ltsc2021": "Office LTSC 2021 (PerpetualVL2021)",
            "ltsc2024": "Office LTSC 2024 (PerpetualVL2024)"}
PERPETUAL_VL = {"2019": "Office 2019 Perpetual (PerpetualVL2019)", "2021": "Office LTSC 2021 (PerpetualVL2021)",
                "2024": "Office LTSC 2024 (PerpetualVL2024)"}
GUID_RX = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
MSI_OFFICE_RX = re.compile(r"^Microsoft (Office|Visio|Project)\b(?!.*(Proof|MUI|Language|Sprach|Shared|Components|Komponenten|"
                           r"Click-to-Run|Klick-und-Los|Viewer|Web Components|Live Meeting|Interop|Runtime|Access database engine))"
                           r".*?\b(20(?:07|10|13|16|19))\b", re.I)
C2R_NAME_RX = re.compile(r" - [a-z]{2}-[a-z]{2,4}$", re.I)   # "Microsoft 365 Apps for enterprise - de-de" (Click-to-Run)

# Known versions: the ready-made collections show them even without computers ("(0)"); newer ones come by themselves
KNOWN_WIN = {"Windows 11": ["21H2", "22H2", "23H2", "24H2", "25H2", "26H2"], "Windows 10": ["22H2"]}
KNOWN_SERVER = ["2016", "2019", "2022", "2025"]
KNOWN_OFFICE = ["Microsoft 365 Apps", "Office LTSC 2024", "Office 2024", "Office LTSC 2021", "Office 2021", "Office 2019",
                "Office 2016"]


def _today():
    return datetime.date.today().isoformat()


def grace_days():
    return int(db.setting("update_grace_days") or 0)


# --- What the computer runs ----------------------------------------------------------------------------------------
def _extra(c):
    try:
        return json.loads(c.get("extra") or "{}") or {}
    except (TypeError, ValueError):
        return {}


def windows_info(c):
    """{family, version, build, ubr, server, ltsc, enterprise, edition} or None (no Windows data yet)."""
    name = str(c.get("os_name") or "")
    m = re.match(r"^(\d+)(?:\.(\d+))?", str(c.get("os_build") or ""))
    if not name or not m:
        return None
    x = _extra(c)
    edition = str(x.get("os_edition") or "")
    pt = str(x.get("product_type") or "")
    server = "Server" in name or pt in ("2", "3")
    if server:
        sm = re.search(r"Server (\d{4})", name)
        family = f"Windows Server {sm.group(1)}" if sm else "Windows Server"
    else:
        fm = re.search(r"Windows (11|10|8\.1|8|7)\b", name)
        family = f"Windows {fm.group(1)}" if fm else "Windows"
    try:
        esu = int(x.get("os_esu") or 0)
    except (TypeError, ValueError):
        esu = 0
    return {"family": family, "version": str(c.get("os_display_version") or "").upper(), "build": int(m.group(1)), "esu": esu,
            "ubr": int(m.group(2)) if m.group(2) else None, "server": server, "edition": edition,
            "ltsc": bool(re.search(r"(?i)enterprises(n|eval)?$", edition)),  # EnterpriseS, IoTEnterpriseS, EnterpriseSN
            "enterprise": bool(re.match(r"(?i)(enterprise|education|iotenterprise|servers?)", edition)) or not edition}


# 2.68.14: since January 2026 Windows Server 2025 has its own patch level (UBR) on build 26100 (26100.32230 and later,
# KB5073379), while Windows 11 24H2 stays on 26100.7xxx-10xxx. A reference per build alone made every Windows 11 24H2
# "veraltet" (target = the Server 2025 UBR) - so Windows Server gets its own reference line per build.


def win_key(build, server):
    """Reference key of a Windows build: "26100" (client) or "26100-server"."""
    return f"{int(build)}-server" if server else str(int(build))


def esu_info(w):
    """2.43: (ESU year, end) for a Windows 10 (non-LTSC) past its support end, else (0, None).
    1. licensed ESU year from the scan (activation IDs, commercial ESU);
    2. otherwise the patch level: a build Microsoft released after the end of support only comes with ESU
       (also consumer ESU or ESU via Windows 365/Intune) - it covers the ESU year in which the build was released."""
    if w["server"] or w["ltsc"] or w["family"] != "Windows 10" or w.get("build", 0) < 19044:
        return 0, None
    yr = int(w.get("esu") or 0)
    if yr in ESU_END:
        return yr, ESU_END[yr]
    if w.get("ubr") is None:
        return 0, None
    # only Microsoft's release date counts - "first seen in the environment" would make every old build look new
    rel = db.val("SELECT released FROM update_refs WHERE kind='win' AND key=? AND value=? AND source='msrc'",
                 (str(w["build"]), str(w["ubr"])))
    if rel and rel > WIN10_LAST:
        for y in sorted(ESU_END):
            if rel <= ESU_END[y]:
                return -y, ESU_END[y]   # negative = recognised by the patch level, not by the license
        return -max(ESU_END), ESU_END[max(ESU_END)]
    return 0, None


def windows_end(w):
    """End of support (ISO date) or None (unknown = no statement)."""
    fam = w["family"]
    if w["server"]:
        y = fam.rsplit(" ", 1)[-1]
        return SERVER_END.get(y)
    if fam in ("Windows 7", "Windows 8", "Windows 8.1"):
        return "2023-01-10"
    if w["ltsc"]:
        e = LTSC_END.get(w["build"])
        return (e[1] if "iot" in w["edition"].lower() else e[0]) if e else None
    if fam == "Windows 10":
        yr, esu_end = esu_info(w)
        if yr:
            return esu_end
    e = WIN_CLIENT_END.get((fam, w["version"]))
    if e:
        return e[1] if w["enterprise"] else e[0]
    if fam == "Windows 10":
        return WIN10_LAST
    return None


def _office_product(rid):
    """ProductReleaseId (e.g. ProPlus2024Volume, O365ProPlusRetail, VisioPro2021Volume) -> (name, year or None)."""
    r = rid.strip()
    low = r.lower()
    if not r:
        return None, None
    y = re.search(r"(20(?:16|19|21|24))", r)
    year = y.group(1) if y else None
    if low.startswith(("o365", "m365")):
        return "Microsoft 365 Apps", None
    app = "Visio" if low.startswith("visio") else "Project" if low.startswith("project") else "Office"
    if not year:
        return (f"{app} (Microsoft 365)" if app != "Office" else "Microsoft 365 Apps"), None
    if app != "Office":
        return f"{app} {year}", year
    ltsc = "volume" in low and year in ("2021", "2024")
    return (f"Office LTSC {year}" if ltsc else f"Office {year}"), year


def c2r_channel(c2r):
    """Channel name of a Click-to-Run installation or None (unknown): GUID in UpdateChannel, CDNBaseUrl or AudienceId
    (UpdateChannel can be a network share), otherwise AudienceData ("Production::LTSC2024")."""
    for k in ("channel", "cdn", "audience_id"):
        g = GUID_RX.search(str(c2r.get(k) or ""))
        if g:
            return CHANNELS.get(g.group(0).lower(), "Kanal " + g.group(0).lower())
    aud = str(c2r.get("audience") or "").split("::")[-1]
    return AUDIENCE.get(re.sub(r"[^a-z0-9]", "", aud.lower())) if aud else None


def office_installs(c, software=None):
    """Office installations of a computer: [{product, version, channel, kind, year}] - Click-to-Run from the scan,
    MSI from the software list."""
    out = []
    c2r = _extra(c).get("office_c2r") or {}
    if isinstance(c2r, dict) and c2r.get("version"):
        ch = c2r_channel(c2r)
        seen = set()
        for rid in str(c2r.get("products") or "").split(","):
            name, year = _office_product(rid)
            if name and name not in seen:
                seen.add(name)
                pch = ch
                if pch is None:
                    # 2.44.3: a volume product of Office 2019/LTSC 2021/2024 has exactly one channel
                    pch = PERPETUAL_VL.get(year or "") if "volume" in rid.lower() else None
                out.append({"product": name, "version": str(c2r["version"]), "channel": pch or "unbekannter Kanal",
                            "kind": "Klick-und-Los", "year": year})
    if software is None:
        software = db.q("SELECT name, version FROM software WHERE computer_id=?", (c["id"],))
    have = {o["product"] for o in out}
    for s in software:
        n = str(s.get("name") or "")
        if C2R_NAME_RX.search(n):
            continue
        m = MSI_OFFICE_RX.match(n)
        if not m:
            continue
        app = {"office": "Office", "visio": "Visio", "project": "Project"}[m.group(1).lower()]
        prod = f"{app} {m.group(3)}"
        if prod in have:
            continue
        have.add(prod)
        out.append({"product": prod, "version": str(s.get("version") or ""), "channel": "MSI", "kind": "MSI", "year": m.group(3)})
    return out


def office_end(o):
    if o["product"].startswith("Microsoft 365") or o["product"].endswith("(Microsoft 365)"):
        return None
    return OFFICE_END.get(o.get("year") or "")


# --- References: what is current ----------------------------------------------------------------------------------
def _vkey(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v or "")))


def note_ref(kind, key, value, released=None, source="env"):
    """Remembers a state (e.g. kind "win", key "26100", value "7171") - first sighting/release date stays."""
    if key in (None, "") or value in (None, ""):
        return
    db.ex("INSERT OR IGNORE INTO update_refs(kind, key, value, released, source) VALUES(?,?,?,?,?)",
          (kind, str(key), str(value), released or _today(), source))
    if source != "env":
        # Microsoft's date is the real one - also for a value the environment had seen first
        db.ex("UPDATE update_refs SET released=MIN(released, ?), source=? WHERE kind=? AND key=? AND value=?",
              (released or _today(), source, kind, str(key), str(value)))


def target(kind, key, days=None):
    """(highest value released at least `days` ago, its row) - (None, None) if none; refs exist -> see has_refs."""
    days = grace_days() if days is None else days
    cutoff = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    rows = db.q("SELECT value, released, source FROM update_refs WHERE kind=? AND key=? AND released<=?", (kind, str(key), cutoff))
    if not rows:
        return None, None
    best = max(rows, key=lambda r: _vkey(r["value"]))
    return best["value"], best


def has_refs(kind, key):
    return bool(db.val("SELECT 1 FROM update_refs WHERE kind=? AND key=? LIMIT 1", (kind, str(key))))


def _compare(kind, key, have):
    if have in (None, ""):
        return "unbekannt", ""
    if not has_refs(kind, key):
        return "unbekannt", ""
    tgt, row = target(kind, key)
    if tgt is None or _vkey(have) >= _vkey(tgt):
        return "aktuell", tgt or ""
    return "veraltet", tgt


# --- Office: Microsoft's channel data -----------------------------------------------------------------------------
def _ms_date(v):
    """Date of the feed as ISO (tolerant: ISO, dd/MM/yyyy, MM/dd/yyyy) - None for empty/"0001-01-01"."""
    t = str(v or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", t)
    if m:
        return None if m.group(1) < "1900" else f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"^(\d{1,2})[./](\d{1,2})[./](\d{4})", t)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), m.group(3)
        day, mon = (b, a) if b > 12 else (a, b)   # day first unless impossible (as documented for the feed)
        if y < "1900" or not (1 <= mon <= 12 and 1 <= day <= 31):
            return None
        return f"{y}-{mon:02d}-{day:02d}"
    return None


def parse_office_releases(doc):
    """{channel name: {"latest": "16.0.b.r", "versions": {build: {"value", "released", "eos", "name"}}}} from the feed."""
    items = doc if isinstance(doc, list) else (doc.get("value") or doc.get("releases") or []) if isinstance(doc, dict) else []
    out: dict[str, dict] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        cid = re.sub(r"[^a-z0-9]", "", str(it.get("channelId") or it.get("channel") or "").lower())
        ch = OFFICE_CHANNEL_IDS.get(cid)
        if not ch:
            continue
        ent = out.setdefault(ch, {"latest": "", "versions": {}})
        lv = str(it.get("latestVersion") or "").strip()
        if OFFICE_VER_RX.match(lv) and _vkey(lv) > _vkey(ent["latest"]):
            ent["latest"] = lv
        for v in it.get("officeVersions") or []:
            if not isinstance(v, dict):
                continue
            m = OFFICE_VER_RX.match(str(v.get("legacyVersion") or ""))
            if not m:
                continue
            b = m.group(1)
            val = f"16.0.{b}.{m.group(2)}"
            old = ent["versions"].get(b)
            if old and _vkey(old["value"]) >= _vkey(val):
                continue
            ent["versions"][b] = {"value": val, "released": _ms_date(v.get("availabilityDate")),
                                  "eos": _ms_date(v.get("endOfSupportDate")), "name": str(v.get("releaseVersion") or "")[:20]}
            if _vkey(val) > _vkey(ent["latest"]):
                ent["latest"] = val
    return {k: v for k, v in out.items() if v["versions"] or v["latest"]}


def fetch_office(get=None):
    """Microsoft's Office channel data -> update_refs (source "ms") + snapshot in the settings. Returns the number of channels."""
    get = get or _get_json
    data = parse_office_releases(get(OFFICE_RELEASES))
    if not data:
        return 0
    for ch, ent in data.items():
        for v in ent["versions"].values():
            note_ref("office", ch, v["value"], v["released"] or _today(), source="ms")
    db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_office_ms', ?)",
          (json.dumps({"at": _today(), "channels": data}, ensure_ascii=False),))
    return len(data)


def _office_ms():
    try:
        d = json.loads(db.val("SELECT value FROM settings WHERE key='update_office_ms'") or "{}")
    except (TypeError, ValueError):
        return {}
    if not db.setting("update_msrc"):
        return {}
    return d.get("channels") or {}


def _compare_office(channel, have, ms=None):
    """2.44: with Microsoft's channel data the installation is compared within ITS version (build branch, e.g. 17928 =
    2408 on Semi-Annual) - a version Microsoft no longer supports in this channel is "veraltet" (target: newest of the
    channel). Without Microsoft data: newest state of the channel in the own environment (as before)."""
    ms = _office_ms() if ms is None else ms
    ent = ms.get(channel)
    m = OFFICE_VER_RX.match(str(have or ""))
    if not ent or not m:
        return _compare("office", channel, have)
    ver = ent["versions"].get(m.group(1))
    if not ver or (ver.get("eos") and ver["eos"] < _today()):
        latest = ent.get("latest") or ""
        return ("veraltet", latest) if latest and _vkey(have) < _vkey(latest) else ("aktuell", latest)
    cutoff = (datetime.date.today() - datetime.timedelta(days=grace_days())).isoformat()
    rows = db.q("SELECT value FROM update_refs WHERE kind='office' AND key=? AND released<=? AND value LIKE ?",
                (channel, cutoff, f"16.0.{m.group(1)}.%"))
    tgt = max((r["value"] for r in rows), key=_vkey, default=None)
    if tgt is None or _vkey(have) >= _vkey(tgt):
        return "aktuell", tgt or ver["value"]
    return "veraltet", tgt


def evaluate(cid):
    """Status of one computer: computers.win_update/office_update and the Office table (inventory_data 'office')."""
    c = db.q1("SELECT * FROM computers WHERE id=?", (cid,))
    if not c:
        return None
    today = _today()
    w = windows_info(c)
    win, info = "unbekannt", ""
    if w:
        end = windows_end(w)
        if w["ubr"] is not None:
            note_ref("win", win_key(w["build"], w["server"]), w["ubr"])
        yr, _esu_end = esu_info(w)
        de_end = ".".join(reversed(end.split("-"))) if end else ""
        # whole sentences (one template each) - so the interface can translate them
        if end and end < today:
            win = "ohne Support"
            if yr > 0:
                info = f"ESU Jahr {yr} bis {de_end} – abgelaufen"
            elif yr < 0:
                info = f"ESU (am Patchstand erkannt) bis {de_end} – abgelaufen"
            else:
                info = f"Support endete am {de_end}"
        else:
            win, tgt = _compare("win", win_key(w["build"], w["server"]), w["ubr"])
            if tgt:
                if yr > 0:
                    info = f"ESU Jahr {yr} bis {de_end}; {w['build']}.{w['ubr']} – aktuell ist {w['build']}.{tgt}"
                elif yr < 0:
                    info = f"ESU (am Patchstand erkannt) bis {de_end}; {w['build']}.{w['ubr']} – aktuell ist {w['build']}.{tgt}"
                else:
                    info = f"{w['build']}.{w['ubr']} – aktuell ist {w['build']}.{tgt}"
            elif yr > 0:
                info = f"ESU Jahr {yr} bis {de_end}"
            elif yr < 0:
                info = f"ESU (am Patchstand erkannt) bis {de_end}"
    rows = []
    for o in office_installs(c):
        end = office_end(o)
        if o["kind"] != "MSI":
            note_ref("office", o["channel"], o["version"])
        if end and end < today:
            st, tgt = "ohne Support", ""
        elif o["kind"] == "MSI":
            st, tgt = "unbekannt", ""   # MSI patches come as single KBs - no build to compare
        else:
            st, tgt = _compare_office(o["channel"], o["version"])
        rows.append({"product": o["product"], "version": o["version"], "channel": o["channel"], "kind": o["kind"],
                     "status": st, "current": tgt, "support_end": end or ""})
    office = max((r["status"] for r in rows), key=lambda s: RANK[s]) if rows else "kein Office"
    db.ex("UPDATE computers SET win_update=?, win_update_info=?, office_update=? WHERE id=?", (win, info, office, cid))
    db.ex("INSERT INTO inventory_data(computer_id, category, json, updated) VALUES(?,?,?,?) "
          "ON CONFLICT(computer_id, category) DO UPDATE SET json=excluded.json, updated=excluded.updated",
          (cid, "office", json.dumps(rows, ensure_ascii=False), util.now()))
    return {"win": win, "info": info, "office": office, "office_rows": rows, "windows": w}


def evaluate_all():
    ids = [r["id"] for r in db.q("SELECT id FROM computers")]
    for cid in ids:     # references from all computers first, then the status (independent of the order)
        c = db.q1("SELECT * FROM computers WHERE id=?", (cid,))
        w = windows_info(c)
        if w and w["ubr"] is not None:
            note_ref("win", win_key(w["build"], w["server"]), w["ubr"])
        for o in office_installs(c):
            if o["kind"] != "MSI":
                note_ref("office", o["channel"], o["version"])
    for cid in ids:
        evaluate(cid)
    try:
        from . import collections_
        collections_.invalidate()
    except Exception:  # noqa: BLE001
        pass
    return len(ids)


# --- Microsoft (MSRC CVRF): patched builds of the last patch days ---------------------------------------------------
def _get_json(url, timeout=120):
    from . import proxy
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "POCKET-KNIFE"})
    with proxy.urlopen(req, timeout=timeout) as r:
        data = r.read(MAX_DOC + 1)
    if len(data) > MAX_DOC:
        raise ValueError("Antwort zu groß")
    return json.loads(data.decode("utf-8-sig"))


def _cvrf_products(doc):
    """ProductID -> product name from the ProductTree (FullProductName and the nested branches)."""
    out: dict[str, str] = {}
    tree = doc.get("ProductTree") or {}
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        for k in ("FullProductName", "Items", "Branch"):
            if k in node:
                stack.append(node[k])
        pid, name = node.get("ProductID"), node.get("Value")
        if pid is not None and isinstance(name, str):
            out[str(pid)] = name
    return out


def parse_cvrf(doc):
    """{reference key: (ubr, released)} from one CVRF document (Remediations[].FixedBuild like 10.0.26100.7171).
    2.68.14: the products of the remediation decide the line - "26100" (Windows client) and/or "26100-server"
    (Windows Server); without product data both (as before)."""
    rel = str(((doc.get("DocumentTracking") or {}).get("InitialReleaseDate") or ""))[:10] or _today()
    names = _cvrf_products(doc)
    out: dict[str, tuple[int, str]] = {}
    for v in doc.get("Vulnerability") or []:
        for r in v.get("Remediations") or []:
            m = FIXED_RX.match(str(r.get("FixedBuild") or ""))
            if not m:
                continue
            b, u = int(m.group(1)), int(m.group(2))
            pids = r.get("ProductID") or []
            prods = [names[str(p)] for p in (pids if isinstance(pids, list) else [pids]) if str(p) in names]
            win = [n for n in prods if "windows" in n.lower()]
            if win:
                lines = {"server" in n.lower() for n in win}
            else:
                lines = {True, False}
            for server in lines:
                k = win_key(b, server)
                if k not in out or u > out[k][0]:
                    out[k] = (u, rel)
    return out


def fetch_msrc(months=2, get=None):
    """Latest patched builds from Microsoft -> update_refs. Returns the number of builds (0 = nothing usable)."""
    get = get or _get_json
    idx = get(MSRC_UPDATES)
    docs = [d for d in (idx.get("value") or []) if d.get("CvrfUrl") and str(d.get("CvrfUrl")).startswith("https://api.msrc.microsoft.com/")]
    docs.sort(key=lambda d: str(d.get("InitialReleaseDate") or ""), reverse=True)
    builds: dict[str, int] = {}
    for d in docs[:months]:
        for k, (u, rel) in parse_cvrf(get(d["CvrfUrl"])).items():
            note_ref("win", k, u, rel, source="msrc")
            builds[k] = max(builds.get(k, 0), u)
    return len({k.split("-")[0] for k in builds})


def refresh(user="System"):
    """Daily: Microsoft data (if enabled), evaluate all computers, update the ready-made collections."""
    if not _lock.acquire(blocking=False):
        return {"busy": True}
    try:
        n_ms, err = 0, ""
        if db.setting("update_msrc"):
            try:
                n_ms = fetch_msrc()
            except Exception as e:  # noqa: BLE001 - offline/proxy: the environment's state still works
                from . import proxy
                err = proxy.safe_error(e) if hasattr(proxy, "safe_error") else str(e)
                pklog.warn("system", f"Update-Status: Microsoft-Daten nicht abrufbar ({err[:200]}) – Vergleich mit dem Stand "
                                     "der eigenen Umgebung.", user=user)
        n_off = 0
        if db.setting("update_msrc"):
            try:
                n_off = fetch_office()
            except Exception as e:  # noqa: BLE001 - offline/proxy/format changed: environment state for Office
                from . import proxy
                oerr = proxy.safe_error(e) if hasattr(proxy, "safe_error") else str(e)
                err = f"{err}; Office – {oerr}" if err else f"Office – {oerr}"
                pklog.warn("system", f"Update-Status: Office-Kanäle von Microsoft nicht abrufbar ({oerr[:200]}) – Vergleich mit "
                                     "dem Stand der eigenen Umgebung.", user=user)
        n = evaluate_all()
        sync_tree()
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_status_at', ?)", (util.now(),))
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_status_msrc', ?)", (str(n_ms),))
        db.ex("INSERT OR REPLACE INTO settings(key, value) VALUES('update_status_office', ?)", (str(n_off),))
        return {"computers": n, "msrc_builds": n_ms, "office_channels": n_off, "error": err}
    finally:
        _lock.release()


# --- Ready-made collections ----------------------------------------------------------------------------------------
def _cond(table, column, op, value):
    return {"type": "cond", "table": table, "column": column, "op": op, "value": value}


def _grp(*items, match="all"):
    return {"type": "group", "match": match, "items": list(items)}


def _node(parent, name, typ="folder", filters=None, sort=0):
    """Ready-made collection (builtin=1) - created once, filters kept up to date; returns its id."""
    row = db.q1("SELECT id, filters FROM collections WHERE builtin=1 AND name=? AND COALESCE(parent_id, 0)=?", (name, parent or 0))
    f = json.dumps(filters or {"type": "group", "match": "all", "items": []}, ensure_ascii=False)
    if row:
        if typ != "folder" and row["filters"] != f:
            db.ex("UPDATE collections SET filters=?, match='all' WHERE id=?", (f, row["id"]))
        return row["id"]
    return db.ex("INSERT INTO collections(name, parent_id, type, match, filters, builtin, sort) VALUES(?,?,?,?,?,1,?)",
                 (name, parent, typ, "all", f if typ != "folder" else None, sort))


def _status_children(parent, label_ok, label_old, table="computer", column="win_update", product=None):
    for i, (label, st) in enumerate(((label_ok, "aktuell"), (label_old, "veraltet"))):
        if product:
            f = _grp(_cond("office", "product", "equals", product), _cond("office", "status", "equals", st))
        else:
            f = _grp(_cond(table, column, "equals", st))
        _node(parent, label, "dynamic", f, i)


def sync_tree():
    """'Windows Updates' and 'Microsoft Office' with a node per version/product - known ones plus all in the inventory."""
    if not db.setting("update_tree"):
        return
    root = _node(None, "Windows Updates", sort=90)
    ws = _node(root, "Arbeitsstationen", sort=0)
    srv = _node(root, "Server", sort=1)
    seen: dict[str, set] = {}
    for c in db.q("SELECT os_name, os_display_version, os_build, extra FROM computers WHERE os_name IS NOT NULL"):
        w = windows_info(c)
        if w and not w["server"] and w["family"] in KNOWN_WIN and w["version"]:
            seen.setdefault(w["family"], set()).add(w["version"])
    for i, fam in enumerate(("Windows 11", "Windows 10")):
        fnode = _node(ws, fam, sort=i)
        for j, ver in enumerate(sorted(set(KNOWN_WIN[fam]) | seen.get(fam, set()))):
            vnode = _node(fnode, f"{fam} {ver}", "dynamic", _grp(
                _cond("computer", "role", "equals", "Arbeitsplatz"), _cond("computer", "os", "contains", fam),
                _cond("computer", "os_display_version", "equals", ver)), j)
            _status_children(vnode, "Aktuell", "Veraltet")
    years = set(KNOWN_SERVER)
    for c in db.q("SELECT os_name FROM computers WHERE os_name LIKE '%Server%'"):
        m = re.search(r"Server (\d{4})", c["os_name"] or "")
        if m:
            years.add(m.group(1))
    for j, y in enumerate(sorted(years)):
        snode = _node(srv, f"Windows Server {y}", "dynamic", _grp(_cond("computer", "os", "contains", f"Server {y}")), j)
        _status_children(snode, "Aktuell", "Veraltet")
    _node(root, "Ohne Support", "dynamic", _grp(_cond("computer", "win_update", "equals", "ohne Support")), 2)
    _node(root, "Neustart ausstehend", "dynamic", _grp(_cond("computer", "pending_reboot", "is_true", "")), 3)
    oroot = _node(None, "Microsoft Office", sort=91)
    prods = set(KNOWN_OFFICE)
    for r in db.q("SELECT json FROM inventory_data WHERE category='office'"):
        try:
            prods.update(x.get("product") for x in json.loads(r["json"] or "[]") if x.get("product"))
        except ValueError:
            pass
    for j, p in enumerate(sorted(prods, key=lambda x: (not x.startswith("Microsoft 365"), x))):
        pnode = _node(oroot, p, "dynamic", _grp(_cond("office", "product", "equals", p)), j)
        _status_children(pnode, "Aktuell", "Veraltet", product=p)
    _node(oroot, "Office ohne Support", "dynamic", _grp(_cond("office", "status", "equals", "ohne Support")), 900)
    _node(oroot, "Kein Office installiert", "dynamic", _grp(_cond("computer", "office_update", "equals", "kein Office")), 901)
    try:
        from . import collections_
        collections_.invalidate()
    except Exception:  # noqa: BLE001
        pass
