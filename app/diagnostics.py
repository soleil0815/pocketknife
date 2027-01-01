"""Diagnostic package (Einstellungen → Wartung): a ZIP file for troubleshooting – it is only downloaded,
never sent on its own.

Contents: version and environment, settings (without passwords, keytab, keys), log of the period,
errors with technical details, statistics on scans and deployments, failed targets with step results.

Anonymize (recommended): computer, user and server names, domain, IP/MAC/mail addresses and AD paths are replaced
by placeholders. The placeholders are permanently the same (table diag_alias) – PC-017 is the same computer in every package.
Features that errors can depend on remain visible: length over 15 characters ("-LANG"), umlauts ("-UML"),
special characters ("-SZ"), short name vs. full DNS name. The mapping stays on the server; it can be looked up in the
UI or downloaded as CSV.
"""
import bisect
import collections
import csv
import html
import io
import json
import os
import platform
import re
import sys
import threading
import zipfile

from . import config, db, util

MAX_LOG_ROWS = 100000
MAX_TARGETS = 3000
MAX_OUTPUT = 3000
DAYS_MAX = 30

SCHEMA = """CREATE TABLE IF NOT EXISTS diag_alias(kind TEXT NOT NULL, real TEXT NOT NULL, alias TEXT NOT NULL, created TEXT,
  PRIMARY KEY(kind, real));
CREATE TABLE IF NOT EXISTS version_history(started_at TEXT PRIMARY KEY, version TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS diag_alias_unique ON diag_alias(kind, alias);"""
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
START_RX = re.compile(r"^POCKET KNIFE (\S+) gestartet\.$")

# Settings whose values contain names/addresses (replaced or shortened as well when anonymizing)
FREE_TEXT_SETTINGS = {"toast_sender", "ldap_cert_pending", "ad_last_status", "proxy_url", "proxy_user", "repo_path", "smtp_host", "smtp_user", "smtp_from", "mail_default_to", "kiosk_notify_to", "kiosk_groups",
                      "kiosk_ous", "dns_servers", "ad_filter", "ad_containers", "public_url", "base_url"}
COMMON_WORDS = {"admin", "administrator", "administrators", "administratoren", "test", "user", "users", "system", "guest",
                "gast", "service", "kiosk", "default", "local", "domain", "server", "online", "offline", "windows", "share"}
NEVER_SETTINGS = re.compile(r"(password|passwort|secret|token|key|keytab|fingerprint)", re.I)


def _ensure():
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            try:
                db.ex(stmt)
            except Exception:  # noqa: BLE001 – e.g. index with placeholders that were already assigned twice (before 2.23)
                pass


# --- Version history --------------------------------------------------------------------------
def record_start():
    """At startup: since when which version has been running. The first time, filled in from the startup messages in the log."""
    _ensure()
    if not db.val("SELECT COUNT(*) FROM version_history", default=0):
        last = None
        for r in db.q("SELECT ts, message FROM logs WHERE category='system' AND message LIKE 'POCKET KNIFE % gestartet.' ORDER BY id"):
            m = START_RX.match(r["message"] or "")
            if m and m.group(1) != last:
                db.ex("INSERT OR IGNORE INTO version_history(started_at, version) VALUES(?,?)", (r["ts"], m.group(1)))
                last = m.group(1)
    cur = db.q1("SELECT version FROM version_history ORDER BY started_at DESC LIMIT 1")
    if not cur or cur["version"] != config.VERSION:
        db.ex("INSERT OR REPLACE INTO version_history(started_at, version) VALUES(?,?)", (util.now(), config.VERSION))


def history():
    _ensure()
    return db.q("SELECT started_at, version FROM version_history ORDER BY started_at")


class _VersionAt:
    """Version that was running at a point in time (entries before the first known version: "vor X")."""

    def __init__(self, hist):
        self.ts = [h["started_at"] for h in hist]
        self.v = [h["version"] for h in hist]

    def __call__(self, ts):
        if not self.ts:
            return config.VERSION
        if not ts:
            return "?"
        i = bisect.bisect_right(self.ts, str(ts)) - 1
        return self.v[i] if i >= 0 else f"vor {self.v[0]}"


def _changelog(oldest):
    """CHANGELOG sections from the oldest version in the period until today (older ones do not count)."""
    try:
        text = open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8").read()
    except OSError:
        return "CHANGELOG.md nicht gefunden.\n"
    parts = re.split(r"(?m)^(?=## pocketknife-)", text)
    out = [parts[0]]
    for sec in parts[1:]:
        out.append(sec)
        m = re.match(r"## pocketknife-(\S+)", sec)
        if oldest and m and m.group(1) == oldest:
            break
        if len(out) > 300:  # weekly security updates: many small versions
            break
    return "".join(out)


def _fixed_list():
    """Self-test checks = list of fixed errors that must not come back (with version)."""
    try:
        src = open(os.path.join(ROOT, "tools", "selftest.py"), encoding="utf-8").read()
    except OSError:
        return "tools/selftest.py nicht gefunden.\n"
    names = re.findall(r'@test\("((?:[^"\\]|\\.)*)"\)', src)
    return ("Behobene Fehler, die der Selbsttest bei jeder Version erneut prüft (Version = seit wann behoben):\n\n"
            + "\n".join(f"- {n}" for n in names) + "\n")


# --- Placeholders ---------------------------------------------------------------------------------
PREFIX = {"dc": "dom", "computer": "PC", "user": "USER", "server": "SRV", "ip": "IP", "mac": "MAC", "mail": "MAIL", "ou": "OU", "group": "GRUPPE",
          "display": "Person", "tenant": "MANDANT"}
ANON_DOMAIN, ANON_NETBIOS = "firma.local", "FIRMA"


def _marks(real):
    """Features that errors can depend on – remain visible in the placeholder."""
    short = real.split(".")[0]
    m = ""
    if len(short) > 15:
        m += "-LANG"
    if re.search(r"[äöüÄÖÜß]|[^\x00-\x7f]", real):
        m += "-UML"
    if re.search(r"[^A-Za-z0-9.\-_ äöüÄÖÜß@\\]", real):
        m += "-SZ"
    return m


class Anonymizer:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.map = {}       # (kind, real_lower) → alias
        self.text = {}      # real text (lower) → alias, for replacement in free text
        self._pairs = None
        self._spaced = None
        if not enabled:
            return
        _ensure()
        self.used = collections.defaultdict(set)   # assigned placeholders per kind
        self.pending = []                          # new mappings – saved in bulk (flush)
        for r in db.q("SELECT kind, real, alias FROM diag_alias"):
            self.map[(r["kind"], r["real"].lower())] = r["alias"]
            self.used[r["kind"]].add(r["alias"])
        self.count = {k: len(v) for k, v in self.used.items()}

    def alias(self, kind, real):
        real = (real or "").strip()
        if not self.enabled or not real:
            return real
        key = (kind, real.lower())
        a = self.map.get(key)
        if a:
            return a
        # Assign the number in memory (build() never runs in parallel) – exactly one name per placeholder
        n = self.count.get(kind, 0)
        while True:
            n += 1
            if kind == "ip":
                a = f"10.99.{n // 250}.{n % 250 + 1}"
            elif kind == "mac":
                a = "02:00:00:00:%02X:%02X" % (n // 256 % 256, n % 256)
            elif kind == "mail":
                a = f"user{n:02d}@{ANON_DOMAIN}"
            else:
                a = f"{PREFIX.get(kind, kind.upper())}-{n:03d}{_marks(real) if kind in ('computer', 'user', 'server') else ''}"
            if a not in self.used[kind]:
                break
        self.count[kind] = n
        self.used[kind].add(a)
        self.pending.append((kind, real, a, util.now()))
        self.map[key] = a
        self._add_pair(kind, key[1], a)
        return a

    # Collect known names (before replacing in free text)
    def learn(self):
        if not self.enabled:
            return
        dom = (config.DOMAIN or "").lower()
        for c in db.q("SELECT name, dns_name, current_user, ip_addresses, mac_addresses, resolved_ip, verified_ip, addr_ip, "
                      "description FROM computers"):
            a = self.alias("computer", c["name"])
            if c["dns_name"] and c["dns_name"].lower() != (c["name"] or "").lower():
                self.text[c["dns_name"].lower()] = f"{a.lower()}.{ANON_DOMAIN}"  # full DNS name stays recognizable as such
            for u in re.split(r"[,;]\s*", c["current_user"] or ""):
                if u.strip():
                    self.alias("user", u.split("\\")[-1].split("@")[0])
        for r in db.q("SELECT DISTINCT username FROM logs WHERE username IS NOT NULL"):
            if _user_part(r["username"]):
                self.alias("user", _user_part(r["username"]))
        for r in db.q("SELECT DISTINCT created_by FROM deployments WHERE created_by IS NOT NULL"):
            u = _user_part(r["created_by"])
            if u and not re.match(r"^(Zeitplan|Regel|Kiosk|system)$", u, re.I):
                self.alias("user", u)
        try:
            for r in db.q("SELECT DISTINCT username, display_name FROM kiosk_requests"):
                if r["username"]:
                    self.alias("user", r["username"])
                if r["display_name"] and r["display_name"] != r["username"]:
                    self.alias("display", r["display_name"])
        except Exception:
            pass
        # AD groups from kiosk approvals (name or DN per line) – group names often reveal the organization
        group_lines = str(db.setting("kiosk_groups") or "").splitlines()
        try:
            for r in db.q("SELECT groups FROM kiosk_items WHERE COALESCE(groups,'')<>''"):
                group_lines += str(r["groups"]).splitlines()
        except Exception:
            pass
        for g in group_lines:
            g = g.strip()
            if g and not re.match(r"^(CN|OU|DC)=", g, re.I):
                self.alias("group", g.split("\\")[-1])
        # Audit 2.29: tenants (names reveal customers), their admin groups, display names of the sessions and
        # computer descriptions (often person names)
        try:
            for t in db.q("SELECT name, admin_group, admin_group_dn FROM tenants"):
                if t["name"]:
                    a = self.alias("tenant", t["name"])
                    esc = html.escape(t["name"], quote=False)
                    if esc != t["name"]:
                        self.text[esc.lower()] = a
                for g in (t["admin_group"], t["admin_group_dn"]):
                    g = str(g or "").strip()
                    m = re.match(r"^CN=((?:[^,\\]|\\.)+)", g, re.I)
                    g = m.group(1) if m else g.split("\\")[-1]
                    if g:
                        self.alias("group", g)
        except Exception:
            pass
        try:
            for r in db.q("SELECT DISTINCT display_name FROM sessions WHERE COALESCE(display_name,'') <> ''"):
                if " " in r["display_name"].strip():
                    self.alias("display", r["display_name"])
        except Exception:
            pass
        # 2.67.2 (audit 2026-12): label printers - names are often rooms or persons, network hosts reveal the network
        # (they appear in the log, e.g. "Etiketten auf „…“ nicht gedruckt: Drucker host:9100 …")
        try:
            for r in db.q("SELECT name, printer_name, host FROM label_printers"):
                for v in (r["name"], r["printer_name"]):
                    v = str(v or "").strip()
                    if v:
                        self.alias("display" if " " in v else "server", v)
                hst = str(r["host"] or "").strip()
                if hst and not re.match(r"^[0-9.:]+$", hst):
                    self.alias("server", hst)
        except Exception:
            pass
        for c in db.q("SELECT description FROM computers WHERE COALESCE(description,'') <> ''"):
            d = c["description"].strip()
            if " " in d and 5 <= len(d) <= 120:  # single words ("Empfang") are mostly roles, not names
                self.alias("display", d)
        for s in list(config.LDAP_SERVERS or []) + [config.PUBLIC_HOSTNAME] + _setting_hosts():
            if s and s.lower() not in ("localhost", "127.0.0.1") and s.lower() != dom:
                self.alias("server", s)
        for u in (config.service_user() if hasattr(config, "service_user") else "", config.BREAKGLASS_USER, config.ACCESS_GROUP,
                  db.setting("proxy_user"), config.repo_user() if hasattr(config, "repo_user") else ""):
            if u:
                self.alias("user" if u != config.ACCESS_GROUP else "group", str(u).split("\\")[-1].split("@")[0])

    def flush(self):
        if self.enabled and self.pending:
            db.exmany("INSERT OR IGNORE INTO diag_alias(kind, real, alias, created) VALUES(?,?,?,?)", self.pending)
            self.pending = []

    # Replacing in free text: extract words and look them up in the dictionary (instead of a huge regex that would have to be
    # recompiled for each new placeholder with thousands of names). Only entries with spaces (persons,
    # groups) go through a small regex.
    def _add_pair(self, kind, real, a):
        if self._pairs is None or kind in ("ip", "mac", "mail", "ou") or len(real) < 3:
            return
        if real in COMMON_WORDS or real in _vocabulary():  # never replace "admin", "Anmeldung" … as a name
            return
        self._pairs[real] = a
        if not WORD_RX.fullmatch(real):
            self._spaced = None

    def _build(self):
        if self._pairs is not None:
            return
        self._pairs, self._spaced = {}, None
        for (kind, real), a in self.map.items():
            self._add_pair(kind, real, a)
        for real, a in self.text.items():
            self._pairs[real] = a
        if (config.DOMAIN or "").strip():
            self._pairs[config.DOMAIN.lower()] = ANON_DOMAIN
        if config.NETBIOS and len(config.NETBIOS) >= 2:
            self._pairs[config.NETBIOS.lower()] = ANON_NETBIOS

    def _replace_words(self, t):
        self._build()
        pairs = self._pairs
        if self._spaced is None:
            # Names that are not recognized as a "word" (spaces, ' & + brackets …), via a small regex
            sp = sorted((k for k in pairs if not WORD_RX.fullmatch(k)), key=len, reverse=True)
            self._spaced = re.compile(r"(?<![\wÄÖÜäöüß-])(" + "|".join(re.escape(k) for k in sp) + r")(?![\wÄÖÜäöüß-])",
                                      re.I) if sp else False
        if self._spaced:
            t = self._spaced.sub(lambda m: pairs.get(m.group(1).lower(), m.group(1)), t)

        def word(m):
            w = m.group(0)
            segs = re.split(r"([._])", w)  # pc7.firma.local, BUCHH-PC7_install.log: replace the longest known part
            out, i = [], 0
            while i < len(segs):
                if segs[i] in (".", "_"):
                    out.append(segs[i])
                    i += 1
                    continue
                hit = None
                for j in range(len(segs), i, -1):
                    if (j - i) % 2 == 0:
                        continue  # must end on a word, not on a separator
                    cand = "".join(segs[i:j]).lower()
                    if cand in pairs:
                        hit = (j, pairs[cand])
                        break
                if hit:
                    out.append(hit[1])
                    i = hit[0]
                else:
                    out.append(segs[i])
                    i += 1
            return "".join(out)
        return WORD_RX.sub(word, t)

    def __call__(self, text):
        """Anonymize free text. Passwords in command lines are always masked – even without anonymization."""
        if text is None:
            return text
        t = _mask_secrets(str(text))
        if not self.enabled:
            return t
        dn_parts = list(config.BASE_DN.split(",")) if config.BASE_DN else []
        # AD paths: DC=beispiel,DC=lan → DC=firma,DC=local; OU=…/CN=… → placeholder
        if dn_parts:
            t = re.sub(re.escape(config.BASE_DN), ",".join("DC=" + p for p in ANON_DOMAIN.split(".")), t, flags=re.I)
        t = re.sub(r"\b(DC)=([^,=\s\\]+)", lambda m: m.group(0) if m.group(2).lower() in ANON_DOMAIN.split(".")
                   else f"{m.group(1)}={self.alias('dc', m.group(2)).lower()}", t, flags=re.I)  # partial domains (DC=sub,…)
        t = re.sub(r"\b(OU)=((?:\\.|[^,\\])+)", lambda m: f"{m.group(1)}={self.alias('ou', m.group(2))}", t)
        t = re.sub(r"\b(CN)=((?:\\.|[^,\\])+)", lambda m: f"{m.group(1)}={self.alias('group', m.group(2))}", t)
        t = re.sub(r"[A-Za-z0-9._%+\-ÄÖÜäöüß]+@[A-Za-z0-9.\-ÄÖÜäöüß]+\.[A-Za-z]{2,}", lambda m: self.alias("mail", m.group(0)), t)
        t = re.sub(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?!\d|\.\d)", lambda m: m.group(1) if _keep_ip(m.group(1)) else self.alias("ip", m.group(1)), t)
        t = re.sub(r"(?<![0-9A-Fa-f:.\-])([0-9A-Fa-f]{2}([:-])[0-9A-Fa-f]{2}(?:\2[0-9A-Fa-f]{2}){4})(?![0-9A-Fa-f:\-]|\.[0-9A-Fa-f])", _mac_sub(self), t)
        t = re.sub(r"(?<![0-9A-Za-z:.])((?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?:%\w+)?)(?![0-9A-Za-z:]|\.\d)",
                   lambda m: m.group(1) if _keep_ip6(m.group(1)) else self.alias("ip", m.group(1).lower()), t)
        # DOMAIN\user – also unknown users (in JSON also with a double backslash)
        if config.NETBIOS:
            t = re.sub(re.escape(config.NETBIOS) + r"(\\+)([A-Za-z0-9._\-$ÄÖÜäöüß]+)",
                       lambda m: f"{ANON_NETBIOS}{m.group(1)}{self.alias('user', m.group(2))}", t, flags=re.I)
        # Failed login: the typed name can be anything (even an accidentally typed password)
        t = re.sub(r"(Anmeldung fehlgeschlagen für ')([^']{1,200})(')", lambda m: m.group(1) + self.alias("user", _user_part(m.group(2)) or "?") + m.group(3), t)
        return self._replace_words(t)


_build_lock = threading.Lock()
# "Word" for the name search in free text: letters of all languages (é, ø, ñ …), digits, dot, underscore, hyphen
WORD_RX = re.compile(r"[^\W_][\w.\-]*")

# Passwords in command lines (step titles, outputs): PASSWORD=…, /p:…, net use … /user:x PASSWORD, -AsPlainText
_SECRET_RXS = [
    (re.compile(r"(?i)\b([\w-]*(?:password|passwort|passwd|kennwort|pwd|secret|token|apikey|api_key)[\w-]*\s*[=:]\s*)"
                r"(\"[^\"]*\"|'[^']*'|[^\s;,]+)"), lambda m: m.group(1) + "***"),
    (re.compile(r"(?i)((?<![\w-])-(?:password|passwort|kennwort|pwd|secret|token)\s+)(\"[^\"]*\"|'[^']*'|\S+)"), lambda m: m.group(1) + "***"),
    (re.compile(r"(?i)(/user:\S+\s+)(?!/)(\"[^\"]*\"|\S+)"), lambda m: m.group(1) + "***"),
    (re.compile(r"(?i)(ConvertTo-SecureString\s+(?:-String\s+)?)(\"[^\"]*\"|'[^']*')"), lambda m: m.group(1) + "'***'"),
    # Audit 2.29: cmdkey /pass:, psexec -p, sqlcmd -P, net user <name> <password>, HTTP credentials, GitHub tokens
    (re.compile(r"(?i)(/pass(?:word)?:)(\"[^\"]*\"|\S+)"), lambda m: m.group(1) + "***"),
    (re.compile(r"(?<=\s)(-[pP]\s+)(?!-)(?![\d:]+(?:\s|$))(\"[^\"]*\"|'[^']*'|\S+)"), lambda m: m.group(1) + "***"),  # ports (-p 8443:8443) are kept
    (re.compile(r"(?i)(\bnet(?:\.exe)?\s+user\s+(?:\"[^\"]*\"|\S+)\s+)(?!/)(\"[^\"]*\"|\S+)"), lambda m: m.group(1) + "***"),
    (re.compile(r"\b([Bb]earer|[Bb]asic|BEARER|BASIC)\s+(?=\S*[\d+/=]|\S*[A-Z]\S*[a-z]|\S*[a-z]\S*[A-Z])[A-Za-z0-9._~+/=\-]{12,}"), lambda m: m.group(1) + " ***"),
    (re.compile(r"\b(?:gh[opusr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), lambda m: "***"),
]


def _mask_secrets(t):
    for rx, fn in _SECRET_RXS:
        t = rx.sub(fn, t)
    return t


def _keep_ip6(a):
    """Not an IPv6 address: times (12:30:45), MAC-like strings, loopback ::1."""
    if re.fullmatch(r"\d{1,2}(:\d{2}){1,3}", a) or a in ("::", "::1") or re.fullmatch(r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", a):
        return True
    core = a.split("%")[0]
    if not re.search(r"[0-9A-Fa-f]", core):
        return True  # only colons, e.g. "[System.IO.File]::"
    return core.count(":") < 3 and "::" not in core


def _user_part(u):
    """"Kiosk: FIRMA\\max" → "max" (log and deployments name the trigger with a prefix)."""
    u = re.sub(r"^(Kiosk|Zeitplan|Regel|Tool):\s*", "", str(u or "").strip(), flags=re.I)
    return u.split("\\")[-1].split("@")[0].strip()


def _mac_sub(an):
    def sub(m):
        mac = m.group(1)
        if mac.upper().startswith("02:00:00:00:"):
            return mac  # already a placeholder
        if m.group(2) == "-" and re.fullmatch(r"[\d-]+", mac):
            return mac  # only digits with hyphens: date/time (e.g. in log file names), not a MAC address
        return an.alias("mac", mac.upper().replace("-", ":"))
    return sub


_vocab = None


def _vocabulary():
    """Words from the POCKET KNIFE texts (from 5 letters) – never replaced as a name in free text. Otherwise a
    user or computer that happens to be called "Anmeldung" would turn every message into "USER-004 fehlgeschlagen"."""
    global _vocab
    if _vocab is None:
        words = set()
        try:
            en = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "i18n", "en.json"), encoding="utf-8"))
            for k, v in en.items():
                if not v:
                    continue
                low_v = v.lower()
                # only words that were translated – names in examples ("FIRMA\\mueller") also appear in the translation
                words.update(w.lower() for w in re.findall(r"[A-Za-zÄÖÜäöüß]{5,}", k) if w.lower() not in low_v)
        except (OSError, ValueError):
            pass
        _vocab = words
    return _vocab


def _keep_ip(ip):
    return ip.startswith("127.") or ip in ("0.0.0.0", "255.255.255.255") or not all(0 <= int(x) <= 255 for x in ip.split("."))


def _setting_hosts():
    out = []
    for k in ("smtp_host", "dns_servers", "repo_path"):
        v = str(db.setting(k) or "")
        if k == "repo_path":
            m = re.match(r"^[\\/]{2}([^\\/]+)", v)
            v = m.group(1) if m else ""
        out += [x.strip() for x in v.replace(";", ",").split(",") if x.strip() and not re.match(r"^\d+\.\d+\.\d+\.\d+$", x.strip())]
    m = re.match(r"^https?://([^/:@]+)", str(db.setting("proxy_url") or ""))
    if m and not re.match(r"^\d+\.\d+\.\d+\.\d+$", m.group(1)):
        out.append(m.group(1))
    return out


# --- Contents --------------------------------------------------------------------------------------
def _csv(rows, cols):
    from . import reports
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(cols)
    for r in rows:
        w.writerow([reports._safe(r.get(c)) for c in cols])  # Audit 2.29: defuse formula injection
    return "\ufeff" + buf.getvalue()


def _norm_msg(m):
    """Message without numbers/names in quotation marks – for counting similar errors."""
    m = re.sub(r"„[^“]*“|\"[^\"]*\"|'[^']*'", "„…“", str(m or ""))
    m = re.sub(r"\d+", "#", m)
    return m[:160]


# Audit 2.61.0: own texts that can hold company names, phone numbers or people - anonymised only "set / not set".
# The label footer never goes into the package (promised since 2.58.1), the others only when anonymising.
OWN_TEXT_SETTINGS = {"reboot_sender", "reboot_msg_restart", "reboot_msg_shutdown", "reboot_msg_deploy", "reboot_msg_step",
                     "reboot_msg_kiosk", "kiosk_title"}
NEVER_TEXT_SETTINGS = {"label_footer"}


def _own_text(k, v):
    if not v or v == db.DEFAULT_SETTINGS.get(k):
        return v
    return f"(eigener Text, {len(str(v))} Zeichen)"


def _settings(an):
    out = {}
    for k in db.DEFAULT_SETTINGS:
        if NEVER_SETTINGS.search(k):
            continue
        v = db.setting(k)
        if k in NEVER_TEXT_SETTINGS:
            v = _own_text(k, v)
        elif k == "proxy_user" and an.enabled and v:
            v = an.alias("user", _user_part(v))  # the whole value is an account – also replace short names
        elif k == "wol_relays" and an.enabled and v:
            v = ", ".join(an.alias("computer", x.strip()) for x in str(v).split(",") if x.strip())  # computer names
        elif k in OWN_TEXT_SETTINGS and an.enabled:
            v = _own_text(k, v)
        elif k in FREE_TEXT_SETTINGS and an.enabled:
            v = an(v)
        out[k] = v
    return out


def _environment(an):
    from . import scheduler
    env = {
        "version": config.VERSION, "python": sys.version.split()[0], "platform": platform.platform(),
        "uid": os.getuid() if hasattr(os, "getuid") else None, "created": util.now(),
        "domain": an(config.DOMAIN), "netbios": an(config.NETBIOS), "ldap_servers": [an(s) for s in config.LDAP_SERVERS],
        "base_dn": an(config.BASE_DN), "winrm": {"https": config.WINRM_HTTPS, "port": config.WINRM_PORT, "auth_env": config.WINRM_AUTH},
        "https": config.HTTPS, "session_hours": config.SESSION_HOURS,
        "scheduler": {k: v for k, v in (getattr(scheduler, "state", {}) or {}).items()},
    }
    try:
        from . import kerberos
        env["kerberos"] = {"mode": kerberos.mode(), "available": kerberos.available()[0]}
    except Exception:
        pass
    try:
        # 2.61.0: connection type to the AD; without certificate: the negotiated method (reason anonymised)
        from . import ad
        st = ad.sasl_state()
        env["ldap"] = {"security": ad.security(), "port": ad.port(), "ca_file": bool(ad.CA_FILE),
                       "strict": bool(db.setting("ldap_cert_strict")), "sasl_mech": st.get("mech") or "",
                       "sasl_kerberos_reason": an(st.get("reason") or ""), "sasl_since": st.get("at") or ""}
    except Exception:
        pass
    try:
        from . import guard
        g = guard.status()
        env["guard"] = {"paused": g.get("paused"), "reason": an(g.get("reason")), "since": g.get("since")}
    except Exception:
        pass
    try:
        env["db"] = db.stats()
    except Exception:
        pass
    counts = {}
    for t in ("computers", "packages", "deployments", "deployment_targets", "schedules", "collections", "scan_profiles",
              "custom_scanners", "kiosk_items", "kiosk_requests", "logs", "software", "client_cleanup"):
        try:
            counts[t] = db.val(f"SELECT COUNT(*) FROM {t}", default=0)
        except Exception:
            counts[t] = None
    env["counts"] = counts
    env["computers"] = {
        "online": db.val("SELECT COUNT(*) FROM computers WHERE online=1", default=0),
        "winrm": db.val("SELECT COUNT(*) FROM computers WHERE winrm=1", default=0),
        "address_problems": {r["addr_problem"]: r["n"] for r in db.q(
            "SELECT addr_problem, COUNT(*) n FROM computers WHERE COALESCE(addr_problem,'')<>'' GROUP BY addr_problem")},
        "scan_status": {str(r["scan_status"]): r["n"] for r in db.q("SELECT scan_status, COUNT(*) n FROM computers GROUP BY scan_status")},
        "os": {str(r["os"]): r["n"] for r in db.q("SELECT COALESCE(os_name, ad_os, '?') os, COUNT(*) n FROM computers GROUP BY 1 ORDER BY 2 DESC LIMIT 20")},
    }
    return env


def _stats(since, an):
    from . import labels as _labels
    t = db.q("""SELECT t.status, t.exit_code, t.message, t.started_at, t.finished_at, d.name, d.source
                FROM deployment_targets t JOIN deployments d ON d.id = t.deployment_id WHERE COALESCE(t.finished_at, t.started_at, d.created_at) >= ?""",
             (since,))
    by_pkg = collections.defaultdict(lambda: {"targets": 0, "success": 0, "failed": 0, "seconds": []})
    for r in t:
        p = by_pkg[an(r["name"]) or "?"]
        p["targets"] += 1
        if r["status"] in ("success", "failed"):
            p[r["status"]] += 1
        a, b = util.parse(r["started_at"]), util.parse(r["finished_at"])
        if a and b:
            p["seconds"].append(int((b - a).total_seconds()))
    pkgs = {}
    for k, v in by_pkg.items():
        s = sorted(v["seconds"])
        pkgs[k] = {"targets": v["targets"], "success": v["success"], "failed": v["failed"],
                   "seconds_median": s[len(s) // 2] if s else None, "seconds_max": s[-1] if s else None}
    sh = db.q("SELECT status, duration_ms, error, profile_name FROM scan_history WHERE ts >= ?", (since,))
    dur = sorted(r["duration_ms"] or 0 for r in sh if r["duration_ms"])
    return {
        "since": since,
        "deployment_targets": dict(collections.Counter(r["status"] for r in t)),
        "deployment_sources": dict(collections.Counter(r["source"] for r in t)),
        "exit_codes": dict(collections.Counter(str(r["exit_code"]) for r in t if r["status"] == "failed").most_common(20)),
        "top_failures": collections.Counter(_norm_msg(an(r["message"])) for r in t if r["status"] == "failed").most_common(25),
        "packages": pkgs,
        "scans": dict(collections.Counter(r["status"] for r in sh)),
        "scan_ms": {"median": dur[len(dur) // 2] if dur else None, "p95": dur[int(len(dur) * 0.95)] if dur else None, "max": dur[-1] if dur else None},
        "scan_profiles": dict(collections.Counter(an(r["profile_name"]) for r in sh)),
        "top_scan_errors": collections.Counter(_norm_msg(an(r["error"])) for r in sh if r["status"] != "OK" and r["error"]).most_common(25),
        "log_levels": {r["level"]: r["n"] for r in db.q("SELECT level, COUNT(*) n FROM logs WHERE ts >= ? GROUP BY level", (since,))},
        "log_top_warnings": collections.Counter(_norm_msg(an(r["message"])) for r in db.q(
            "SELECT message FROM logs WHERE ts >= ? AND level IN ('WARN','ERROR')", (since,))).most_common(40),
        "kiosk_requests": {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM kiosk_requests WHERE created_at >= ? GROUP BY status", (since,))},
        "chains": _chains(since),
        "repo_edits": _repo_edits(since),
        "pslint": _pslint(),
        "crashed_programs": _crashes(),
        "pscheck": _pscheck(),
        "inuse": _inuse(since),
        "marks": _warnmarks(since),
        # 2.60.0: tabs of the last opened computers - how many users use them (counts only)
        "recent_tabs": {"users": db.val("SELECT COUNT(*) FROM user_prefs WHERE key='recent_computers' AND value NOT IN ('', '[]')", (), 0)},
        "ad_collections": {  # 2.69.1: OU/group collections - counts only
            "ou": db.val("SELECT COUNT(*) FROM collections WHERE ad_kind='ou'", (), 0),
            "group": db.val("SELECT COUNT(*) FROM collections WHERE ad_kind='group'", (), 0),
            "without_guid": db.val("SELECT COUNT(*) FROM collections WHERE ad_kind IN ('ou', 'group') AND ad_guid IS NULL", (), 0),
            "gone_but_used": db.val("SELECT COUNT(*) FROM collections c JOIN collections p ON p.id=c.parent_id AND p.ad_kind='gone'", (), 0)},
        "dashboard": __import__("app.dashboard", fromlist=["summary"]).summary(),  # 2.69.0: customised overviews (counts only)
        "labels": {"prints": db.val("SELECT COUNT(*) FROM logs WHERE ts >= ? AND message LIKE 'Etiketten gedruckt:%'", (since,), 0),
                   "central_footer": bool(db.setting("label_footer")),  # 2.58.1: only whether one is set, never the text
                   # 2.62.0: size (preset or own), label printers by type and connection, direct prints and failures
                   "size": db.setting("label_size") if db.setting("label_size") in _labels.SIZES else "own",
                   "printers": {f"{r['lang']}/{r['kind']}": r["n"] for r in db.q("SELECT lang, kind, COUNT(*) n FROM label_printers GROUP BY lang, kind")},
                   "printers_with_error": db.val("SELECT COUNT(*) FROM label_printers WHERE COALESCE(last_error, '') != ''", (), 0),
                   # 2.67.2: network printers assigned to tenants (for their OU admins) / only for main admins
                   "net_printers_for_tenants": db.val("SELECT COUNT(*) FROM label_printers WHERE kind='net' AND COALESCE(tenant_ids, '') NOT IN ('', '[]')", (), 0),
                   "net_printers_main_only": db.val("SELECT COUNT(*) FROM label_printers WHERE kind='net' AND COALESCE(tenant_ids, '') IN ('', '[]')", (), 0),
                   "direct_prints": db.val("SELECT COUNT(*) FROM logs WHERE ts >= ? AND message LIKE 'Etiketten gedruckt:% auf „%'", (since,), 0),
                   "direct_failed": db.val("SELECT COUNT(*) FROM logs WHERE ts >= ? AND message LIKE 'Etiketten auf „%nicht gedruckt:%'", (since,), 0)},
    }


def _pslint():
    """2.52.0: hints for own PowerShell code since the start (checks, with findings, findings per kind - never code)."""
    from . import pslint
    out = pslint.stats()
    try:   # 2.56.1: stored own code with hints (scanners, tools, package steps) - counts only
        out["own_code"] = pslint.overview_counts()
    except Exception as e:  # noqa: BLE001
        out["own_code"] = {"error": type(e).__name__}
    return out


def _pscheck():
    """2.54.0: check mode "PowerShell-Protokoll" - on/off, calls and entries 4100/4104 per POCKET KNIFE function (counts
    only; the texts are in the report the admin copies himself)."""
    from . import pscheck
    return pscheck.stats()


# Audit 2026-11 (2.61.0): "Liefert seit der Änderung … die Spalte(n) X nicht mehr" is a lost column, not "no values" -
# it has to be checked before the general "Liefert" prefix
MARK_REASONS = (("lint", "Warnung im PowerShell-Protokoll"), ("errors", "Fehler auf "), ("column_missing", "die Spalte(n) "),
                ("no_values", "Liefert"), ("column_missing", "Spalte „"), ("column_checked", "Die Sammlung „"), ("scanner_off", "Ausgeschaltet"),
                ("missing_reference", "Nicht auswertbar: Verweis fehlt"), ("not_evaluable", "Nicht auswertbar"),
                ("break", "Bruch"), ("scanner", "Scanner „"), ("target", "Ziel „"))


def _warnmarks(since):
    """2.57.0: the yellow "!" - how many scanners/tools/profiles/collections/packages carry it and why (reason categories),
    exports/imports of tools, scanners, profiles and collections in the period. Counts only - never names or code."""
    from . import health
    try:
        m = health.marks()
    except Exception as e:  # noqa: BLE001
        return {"error": type(e).__name__}
    reasons: dict = {}
    for kind in ("scanner", "tool", "profile", "collection", "package"):
        for why in (m.get(kind) or {}).values():
            for w in why:
                cat = next((k for k, pre in MARK_REASONS if w.startswith(pre) or (k == "column_missing" and pre in w)), "other")
                reasons[f"{kind}:{cat}"] = reasons.get(f"{kind}:{cat}", 0) + 1
    return {"per_kind": {k: len(m.get(k) or {}) for k in ("scanner", "tool", "profile", "collection", "package")},
            "reasons": reasons,
            "scanners_changed": db.val("SELECT COUNT(*) FROM custom_scanners WHERE updated_at IS NOT NULL", (), 0),
            "config_exports": db.val("SELECT COUNT(*) FROM logs WHERE ts >= ? AND message LIKE 'Konfiguration exportiert%'", (since,), 0),
            "config_imports": db.val("SELECT COUNT(*) FROM logs WHERE ts >= ? AND message LIKE 'Konfigurations-Import:%'", (since,), 0)}


def _inuse(since):
    """2.56.0: update lock - checks since the start (busy/free/unknown/errors, retries, manual checks), postponed
    targets now (count, longest wait in days, checks), postponements in the period, settings and how often packages and
    schedules use it. Counts only - never computer, user or program names."""
    from . import inuse
    rows = db.q("SELECT since, checks, prog FROM inuse_postponed")
    now = util.parse(util.now())
    waits = sorted(int((now - util.parse(r["since"])).total_seconds() // 86400) for r in rows if util.parse(r["since"]))
    return {
        "enabled": inuse.enabled(), "retry_minutes": inuse.retry_minutes(), "warn_days": inuse.warn_days(),
        "exempt_patterns": len(inuse.exempt_patterns()),
        "background_patterns": len(inuse.background_patterns()),  # 2.68.11
        "since_start": inuse.stats(),
        "postponed_now": len(rows), "postponed_programs": len({r["prog"] for r in rows}),
        "longer_than_warn_days": sum(1 for w in waits if w >= inuse.warn_days()),
        "wait_days_max": waits[-1] if waits else None,
        "checks_max": max((r["checks"] or 0 for r in rows), default=0),
        "postponed_in_period": db.val("SELECT COUNT(*) FROM deployment_targets WHERE status='skipped' AND message LIKE ? "
                                      "AND finished_at >= ?", (inuse.PREFIX + "%", since), 0),
        "packages_with_in_use_procs": db.val("SELECT COUNT(*) FROM packages WHERE COALESCE(in_use_procs, '') <> ''", default=0),
        "packages_in_use_ignore": db.val("SELECT COUNT(*) FROM packages WHERE in_use_ignore=1", default=0),
        # 2.68.19: put on the computer for the next start - entries by state (count, bytes, oldest), what happened since
        # the start (staged/replaced/collected ok-failed/changed files/withdrawn/removed) and why not staged (counts)
        "stage_enabled": bool(db.setting("inuse_stage")),
        # 2.68.20: record of processing activities - which parts are filled in (never the contents)
        "privacy_record": __import__("app.privacy", fromlist=["summary"]).summary(),
        "packages_stage_off": db.val("SELECT COUNT(*) FROM packages WHERE in_use_stage=0", default=0),
        "staged": __import__("app.bereit", fromlist=["summary"]).summary(),
        "staged_results_in_period": db.val("SELECT COUNT(*) FROM deployment_targets WHERE message LIKE 'Beim Start%' "
                                           "AND finished_at >= ?", (since,), 0),
        # 2.68.12: Windows notifications - results by code since start (16 = session locked/disconnected, 13 = no answer)
        "notification_results_since_start": {str(k): v for k, v in sorted(__import__("app.toast", fromlist=["RESULT_COUNTS"]).RESULT_COUNTS.items())},
        # 2.64.0: break check only for packages switched on
        "packages_break_check_on": db.val("SELECT COUNT(*) FROM packages WHERE COALESCE(integrity_check, 0) = 1", default=0),
        "packages_break_check_off": db.val("SELECT COUNT(*) FROM packages WHERE COALESCE(integrity_check, 0) = 0", default=0),
        # 2.67.2 (audit 2026-12): packages that do not start right now - files missing (2.64.2) or a break / deviation
        # found by the break check (2.64.0)
        "packages_files_missing": db.val("""SELECT COUNT(*) FROM packages WHERE json_extract(integrity, '$.state')='broken'
                                            AND COALESCE(json_extract(integrity, '$.light'), 0)""", default=0),
        "packages_break": db.val("""SELECT COUNT(*) FROM packages WHERE json_extract(integrity, '$.state')='broken'
                                    AND NOT COALESCE(json_extract(integrity, '$.light'), 0)""", default=0),
        "packages_break_warn": db.val("SELECT COUNT(*) FROM packages WHERE json_extract(integrity, '$.state')='warn'", default=0),
        # 2.65.0: switches in the overviews - notification per package, exceptions of the up-to-date check (on/off)
        "packages_notify_on": db.val("SELECT COUNT(*) FROM packages WHERE notify_user='on'", default=0),
        "packages_notify_off": db.val("SELECT COUNT(*) FROM packages WHERE notify_user='off'", default=0),
        "exclusions_active": db.val("SELECT COUNT(*) FROM update_exclusions WHERE COALESCE(disabled, 0) = 0", default=0),
        "exclusions_disabled": db.val("SELECT COUNT(*) FROM update_exclusions WHERE COALESCE(disabled, 0) = 1", default=0),
        "schedules_without_lock": db.val("SELECT COUNT(*) FROM schedules WHERE json_extract(options, '$.in_use_wait')=0",
                                         default=0),
    }


def _pscheck_report(an, anonymize):
    """2.54.1: the full report of the check mode (what POCKET KNIFE caused in the computers' PowerShell logs) - names,
    domain, users and addresses replaced like in every other file of the package."""
    from . import pscheck
    s = pscheck.summary()
    if not s["calls"]:
        return ("Prüfmodus PowerShell-Protokoll: keine Daten. Einschalten unter Einstellungen → Wartung → "
                "„PowerShell-Protokoll prüfen“, ein paar Tage normal arbeiten (oder einen Prüflauf starten), dann das "
                "Diagnosepaket erneut herunterladen.\n")
    text = pscheck.report(anon_hosts=False)
    return an(text) if anonymize else text


def _crashes():
    """2.53.2: crashed programs in steps/tools since the start (reason from the client's application log) - counts only."""
    from . import remote
    with remote._crash_lock:
        return dict(remote.CRASH_STATS)


# 2.48.2: The diagnostic package follows the program. Every new database column (db.MIGRATIONS) and every new scan value
# (inventory.MODULE_EXTRA) must either appear in this file or be listed here with the reason why it is not needed -
# the self-test enforces it, so a new feature cannot be forgotten in the package.
_NN_PRIVATE = "persönliche/identifizierende Angabe je PC oder Benutzer – nicht nötig für die Fehlersuche am Programm"
_NN_INVENTORY = "Inventarwert je PC – steht im Inventar, für die Fehlersuche am Programm nicht nötig"
_NN_CONFIG = "Einstellung je Objekt – Wirkung ist an Protokoll, Bereitstellungen und Scans sichtbar"
_NN_INTERNAL = "interner Zeitstempel/Verweis ohne Aussage für die Fehlersuche"
NOT_IN_DIAGNOSTICS = {
    **{k: _NN_PRIVATE for k in ("sessions.confirmed_at", "sessions.last_active", "tenants.admin_group_sid", "computers.ad_location",
                                "collections.ad_dn", "extra.asset_tag", "extra.uuid", "extra.os_serial", "extra.user_states",
                                "software.reg_path", "software.install_location", "software.modify_path", "kiosk_items.icon")},
    **{k: _NN_INVENTORY for k in ("extra.timezone", "extra.chassis", "extra.chassis_name", "extra.bios_manufacturer", "extra.family",
                                  "extra.product_version", "extra.sku", "extra.system_drive", "extra.product_type", "extra.locale",
                                  "extra.smb1_client", "extra.ie_version", "extra.domain_controller", "extra.dotnet",
                                  "extra.last_wu_install", "extra.defender", "extra.bitlocker", "extra.tpm", "extra.firewall",
                                  "extra.antivirus", "extra.memory_slots", "extra.memory_max", "software.size_kb", "software.modified",
                                  "software.no_remove", "software.excluded", "computers.win_update_info")},
    **{k: _NN_CONFIG for k in ("tenants.allow_packages", "tenants.ou_ever", "tenants.allow_scripts", "tenants.collection_ids",
                               "tenants.quota_mb", "update_rules.rule_type", "update_rules.package_id", "update_rules.migrated",
                               "collections.ad_kind", "computers.scan_allowed", "winget_cache.detect_version",
                               "winget_cache.remote_sig", "winget_cache.inst_arch", "winget_cache.x86_sha256", "winget_cache.x86_size", "scan_profiles.scanner_types",
                               "scan_profiles.builtin_key", "packages.conditions", "packages.folder_name", "packages.rescan_profile_id",
                               "packages.ou_edit", "schedules.ou_edit",
                               "kiosk_items.icon_type", "schedules.window")},
    **{k: _NN_INTERNAL for k in ("computers.verified_at", "computers.addr_detail", "computers.addr_checked_at",
                                 "computers.ad_missing_since", "computers.online_since", "scan_history.profile_id",
                                 "kiosk_items.icon_at", "packages.ident_at", "deployments.chain_prev", "winget_releases.base")},
}


def _repo_edits(since):
    """2.49.0: text editor in the repository (counts only, never contents or paths)."""
    from . import remote, repoedit, repofiles
    # 2.50.2: uploads that replaced a file packages use (since the start of the service)
    return {**repoedit.stats(since), "uploads_replaced_in_use": repofiles.STATS["replaced_in_use"],
            "uploads_replaced_packages": repofiles.STATS["replaced_packages"],
            # 2.63.3: files deleted from a package folder after asking; additional file types (counts only)
            "deleted_in_package_folder": repofiles.STATS["deleted_in_folder"],
            "extra_upload_types": len(repofiles.extra_types("repo_upload_types")),
            "extra_edit_types": len(repofiles.extra_types("repo_edit_types")),
            # 2.64.1: SMB sessions the file server ended (expired) and POCKET KNIFE renewed since the start
            "smb_sessions_renewed": remote.STATS["smb_session_renewed"]}


def _chains(since):
    """2.48.2: several packages at once = one deployment per package, chained per computer (2.46)."""
    v = lambda sql, *a: db.val(sql, a, default=0) or 0  # noqa: E731
    return {"chains": v("SELECT COUNT(DISTINCT chain_id) FROM deployments WHERE chain_id IS NOT NULL AND created_at >= ?", since),
            "deployments_in_chains": v("SELECT COUNT(*) FROM deployments WHERE chain_id IS NOT NULL AND created_at >= ?", since),
            "longest": v("SELECT MAX(chain_len) FROM deployments WHERE created_at >= ?", since),
            "stop_on_fail": v("SELECT COUNT(DISTINCT chain_id) FROM deployments WHERE chain_stop=1 AND created_at >= ?", since),
            "from_schedules": v("SELECT COUNT(DISTINCT chain_id) FROM deployments WHERE chain_id IS NOT NULL AND schedule_id IS NOT NULL AND created_at >= ?", since),
            "targets_skipped_by_chain": v("SELECT COUNT(*) FROM deployment_targets t JOIN deployments d ON d.id=t.deployment_id "
                                          "WHERE d.chain_id IS NOT NULL AND t.status='skipped' AND t.message LIKE 'Übersprungen – vorheriges Paket%' "
                                          "AND d.created_at >= ?", since),
            "targets_waiting_now": v("SELECT COUNT(*) FROM deployment_targets t JOIN deployments d ON d.id=t.deployment_id "
                                     "WHERE d.chain_id IS NOT NULL AND t.status='queued' AND COALESCE(d.chain_pos, 1) > 1"),
            "with_tenant": v("SELECT COUNT(*) FROM deployments WHERE tenant_id IS NOT NULL AND created_at >= ?", since),
            "with_target_label": v("SELECT COUNT(*) FROM deployments WHERE COALESCE(target_label,'')<>'' AND created_at >= ?", since)}


def _performance(an):
    """2.44.3: where does time go? Load peaks, duration of the main queries, sizes of the large columns - only names
    of fields and counts, never their contents."""
    import time as _t
    from . import collections_, loadstats, main
    out: dict = {}
    try:
        out["load"] = loadstats.view()
    except Exception as e:  # noqa: BLE001
        out["load"] = str(e)
    adm = {"username": "diagnose", "scope": None, "role": "admin"}
    q: dict = {}
    for name, fn in (("dashboard", lambda: main.api_dashboard(adm)), ("computers", lambda: main.api_computers(0, adm)),
                     ("collections", lambda: main.api_collections(adm)), ("software", lambda: main.api_software(0, adm))):
        a = _t.time()
        try:
            fn()
            q[name] = round((_t.time() - a) * 1000)
        except Exception as e:  # noqa: BLE001
            q[name] = f"Fehler: {an(str(e))[:200]}"
    out["queries_ms"] = q
    tim = []
    for r in db.q("SELECT id, name, type, builtin FROM collections WHERE type='dynamic'"):
        a = _t.time()
        try:
            collections_.count(r["id"])
        except Exception:  # noqa: BLE001
            pass
        tim.append((round((_t.time() - a) * 1000, 1), r["name"] if r["builtin"] else an(r["name"])))
    tim.sort(reverse=True)
    out["collections_ms"] = {"count": len(tim), "total": round(sum(x[0] for x in tim)), "slowest": tim[:10]}
    cols = [r["name"] for r in db.q("PRAGMA table_info(computers)")]
    sizes = sorted(((db.val(f'SELECT SUM(length("{c}")) FROM computers', default=0) or 0, c) for c in cols), reverse=True)
    out["computer_columns_kb"] = {c: round(n / 1024) for n, c in sizes[:10]}
    big = []
    for r in db.q("SELECT name, length(extra) n, extra FROM computers ORDER BY n DESC LIMIT 5"):
        try:
            d = json.loads(r["extra"] or "{}")
        except ValueError:
            d = {}
        keys = sorted(((len(json.dumps(v, default=str)), k) for k, v in d.items()) if isinstance(d, dict) else [], reverse=True)[:8]
        big.append({"computer": an.alias("computer", r["name"]) if an.enabled else r["name"], "kb": round((r["n"] or 0) / 1024),
                    "keys_kb": {k: round(n / 1024, 1) for n, k in keys}})
    out["largest_extras"] = big
    out["inventory_data_kb"] = {r["category"] if not str(r["category"]).startswith("custom:") else "custom": round((r["s"] or 0) / 1024)
                                for r in db.q("SELECT category, SUM(length(json)) s FROM inventory_data GROUP BY category ORDER BY s DESC LIMIT 15")}
    # 2.44.4: what really happened since start - not only the measurement while the package is built
    out["requests_since_start_ms"] = loadstats.durations(25)
    from . import inventory, remote_desktop, scheduler
    out["scan_sizes_since_start"] = {k: dict(v, max_computer=an.alias("computer", v["max_computer"]) if an.enabled and v.get("max_computer")
                                             else v.get("max_computer")) for k, v in list(inventory.scan_sizes().items())[:25]}
    out["database"] = _db_info()
    out["remote_sessions"] = remote_desktop.history()
    tasks = {}
    with loadstats._lock:
        raw = {k: dict(v) for k, v in loadstats._tasks.items()}
    for k, v in raw.items():
        tasks[k] = {"runs": v.get("runs"), "last_at": v.get("last_at"), "last_seconds": v.get("last_wall"),
                    "cpu_seconds": round(v.get("cpu") or 0, 1), "errors": v.get("errors", 0),
                    "last_error": an(v.get("last_error")) if v.get("last_error") else None}
    out["background_tasks"] = tasks
    st = lambda k: db.setting_raw(k)  # noqa: E731
    out["daily"] = {"update_status": st("update_status_at"), "db_maintenance": st("db_maintenance_last"),
                    "backup": an(st("backup_last")), "backup_auto": st("backup_last_auto"),
                    "scheduler_last": {k: util.fmt(__import__("datetime").datetime.fromtimestamp(v)) for k, v in
                                       dict(getattr(scheduler, "_last", {})).items() if isinstance(v, (int, float)) and v > 0}}
    return out


def _db_info():
    """Size per table (dbstat, if available), log file (WAL), free space."""
    info: dict = {}
    try:
        info.update(db.stats())
    except Exception as e:  # noqa: BLE001
        info["error"] = str(e)[:200]
    try:
        info["tables_kb"] = {r["name"]: round(r["s"] / 1024) for r in db.q(
            "SELECT name, SUM(pgsize) s FROM dbstat GROUP BY name ORDER BY s DESC LIMIT 25")}
    except Exception:  # noqa: BLE001 - SQLite without dbstat: number of rows instead
        cnt = {}
        for t in [r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='table'")][:80]:
            try:
                cnt[t] = db.val(f'SELECT COUNT(*) FROM "{t}"', default=0)
            except Exception:  # noqa: BLE001
                pass
        info["table_rows"] = dict(sorted(cnt.items(), key=lambda x: -(x[1] or 0))[:25])
    return info


def _inventory_info(since, an):
    """2.44.4: scan errors per area, winget assignment, clients (PowerShell version/language mode, winget) - counts only."""
    errs: dict = {}
    for r in db.q("SELECT warnings FROM scan_history WHERE ts >= ? AND warnings IS NOT NULL", (since,)):
        for part in str(r["warnings"]).split("; "):
            m = re.match(r"^\s*([A-Za-z_][\w ]{0,30}):\s*(.*)$", part)
            area = m.group(1) if m else "sonstige"
            msg = _norm_msg(an(m.group(2) if m else part))[:160]
            e = errs.setdefault(area, {"count": 0, "top": collections.Counter()})
            e["count"] += 1
            e["top"][msg] += 1
    scan_errors = {k: {"count": v["count"], "top": v["top"].most_common(5)} for k, v in sorted(errs.items(), key=lambda x: -x[1]["count"])}
    v = lambda sql: db.val(sql, default=0)  # noqa: E731
    from . import winget
    st = winget.status()
    wg = {"index_entries": st.get("count"), "index_updated": st.get("updated"), "index_error": st.get("error"),
          "software_rows": v("SELECT COUNT(*) FROM software"), "assigned": v("SELECT COUNT(*) FROM software WHERE winget_id IS NOT NULL"),
          # 2.68.4: version for which the inventory was last matched again after an update
          "winget_rematch_version": v("SELECT value FROM settings WHERE key='winget_rematch_version'"),
          # 2.68.3: programs whose winget mapping the publisher decided (same name from several publishers)
          "winget_ids_decided_by_publisher": len(__import__("app.winget", fromlist=["PUB_DECIDED"]).PUB_DECIDED),
          "assigned_sure": v("SELECT COUNT(*) FROM software WHERE winget_id IS NOT NULL AND winget_sure=1"),
          "outdated": v("SELECT COUNT(*) FROM software WHERE outdated=1"),
          "msix": v("SELECT COUNT(*) FROM software WHERE hive='MSIX'"),
          "msix_builtin_hidden": bool(db.setting("msix_hide_builtin")),
          "overrides": v("SELECT COUNT(*) FROM winget_overrides"),
          "update_packages": v("SELECT COUNT(*) FROM winget_update_packages"),
          # 2.63.0: winget schedules with own packages from the package list, "Verlauf zurücksetzen" rows
          # 2.68.21: switched-off schedules without packages or targets (e.g. imported, still to be fixed)
          "schedules_incomplete": v("SELECT COUNT(*) FROM schedules WHERE enabled=0 AND ((kind='packages' AND "
                                    "COALESCE(json_array_length(packages), 0)=0) OR (COALESCE(json_array_length(targets, '$.computers'), 0)=0 "
                                    "AND COALESCE(json_array_length(targets, '$.collections'), 0)=0))"),
          "schedules_own_packages_on": v("SELECT COUNT(*) FROM schedules WHERE kind='winget' AND COALESCE(json_extract(winget, '$.own_packages'), 1) != 0"),
          "schedules_own_packages_off": v("SELECT COUNT(*) FROM schedules WHERE kind='winget' AND json_extract(winget, '$.own_packages') = 0"),
          "schedule_resets": v("SELECT COUNT(*) FROM schedule_resets"),
          "cache_packages_with_own_steps": v("""SELECT COUNT(*) FROM winget_cache w JOIN packages p ON p.id = w.package_id
                                                 WHERE json_array_length(COALESCE(json_extract(p.steps, '$.pre'), '[]'))
                                                     + json_array_length(COALESCE(json_extract(p.steps, '$.post'), '[]')) > 0"""),
          # 2.67.3: cache packages that first remove an installation of the other installer type (EXE next to MSI)
          "cache_packages_other_type_step": v("""SELECT COUNT(*) FROM winget_cache w JOIN packages p ON p.id = w.package_id
                                                  WHERE p.steps LIKE '%"wc-other"%'"""),
          # 2.68.2: cache packages that wait for the installer only, and targets where a program left behind by an installer was ended
          "cache_packages_wait_main": v("""SELECT COUNT(*) FROM winget_cache w JOIN packages p ON p.id = w.package_id
                                            WHERE p.steps LIKE '%"wait_main": true%' OR p.steps LIKE '%"wait_main":true%'"""),
          "targets_installer_leftover_ended": v("SELECT COUNT(*) FROM deployment_targets WHERE output LIKE '%Vom Installer gestartet und noch offen%'"),
          # 2.68.9: targets skipped as "already installed" (check against the same major version)
          "targets_already_installed": v("SELECT COUNT(*) FROM deployment_targets WHERE output LIKE '%Bereits installiert:%'"),
          # 2.68.7: cache entries that also hold the 32-bit installer
          "cache_entries_with_x86": v("SELECT COUNT(*) FROM winget_cache WHERE COALESCE(x86_file, '') != ''"),
          # 2.68.18: deployments "Bei Heartbeat" and their targets waiting for the computer to come online
          "deployments_on_heartbeat": v("SELECT COUNT(*) FROM deployments WHERE package_json LIKE '%\"on_heartbeat\": true%'"),
          "targets_waiting_heartbeat": v("SELECT COUNT(*) FROM deployment_targets WHERE status='offline'"),
          # 2.68.16: deployments started by hand with "Erzwingen"
          "deployments_forced": v("SELECT COUNT(*) FROM deployments WHERE package_json LIKE '%\"force\": true%'"),
          # 2.68.15: cache packages whose detection keeps the product line (e.g. "Python 3.15*")
          "cache_detect_product_line": sum(1 for r in db.q("""SELECT p.steps FROM winget_cache w JOIN packages p ON p.id = w.package_id""")
                                           if re.search(r'"detect_name": ?"[^"]*\d\*', str(r["steps"] or ""))),
          # 2.68.13: cache checks started right after a new winget catalog (since start)
          "cache_checks_after_catalog": dict(__import__("app.scheduler", fromlist=["AFTER_INDEX"]).AFTER_INDEX),
          # 2.68.7: winget IDs for one architecture replaced by their common ID (e.g. ...DesktopRuntime.8.x86)
          "winget_ids_superseded_arch": len(__import__("app.winget", fromlist=["SUPERSEDED"]).SUPERSEDED),
          # 2.68.6: programs (winget IDs) installed as 32-bit and 64-bit on one computer (e.g. .NET Desktop Runtime)
          "winget_ids_x86_and_x64": v("""SELECT COUNT(DISTINCT lower(winget_id)) FROM (SELECT computer_id, winget_id FROM software
                                         WHERE COALESCE(winget_id, '') != '' AND COALESCE(winget_sure, 1) = 1
                                         GROUP BY computer_id, lower(winget_id)
                                         HAVING SUM(CASE WHEN lower(name) LIKE '%x86%' THEN 1 ELSE 0 END) > 0
                                            AND SUM(CASE WHEN lower(name) LIKE '%x64%' THEN 1 ELSE 0 END) > 0)"""),
          # 2.68.22: deployments in which the check after the installation removed an older second installation
          "dedupe_removed_in_period": db.val("SELECT COUNT(*) FROM deployment_targets WHERE finished_at >= ? AND output LIKE "
                                             "'%Doppelt installiert - es bleibt:%' AND output LIKE '%Ältere Installation entfernen:%'",
                                             (since,), default=0),
          # 2.68.0: programs (winget IDs) installed twice on at least one computer - a winget update removes the older one
          "winget_ids_installed_twice": v("""SELECT COUNT(DISTINCT lower(winget_id)) FROM (SELECT computer_id, winget_id FROM software
                                              WHERE COALESCE(winget_id, '') != '' AND COALESCE(winget_sure, 1) = 1
                                                AND COALESCE(product_code, '') != '' AND COALESCE(hive, '') != 'MSIX'
                                              GROUP BY computer_id, lower(winget_id),
                                                       -- 2.68.8: per architecture like the cleanup (x86 + x64 are no duplicate)
                                                       CASE WHEN lower(name) LIKE '%x86%' THEN 'x86' WHEN lower(name) LIKE '%x64%' THEN 'x64' ELSE '' END
                                              HAVING COUNT(DISTINCT product_code) > 1)"""),
          # 2.61.0: cache entries whose manifest has "Upgrade" switches (only used when updating, like winget)
          "cache_entries": v("SELECT COUNT(*) FROM winget_cache"),
          "cache_with_upgrade_switches": v("SELECT COUNT(*) FROM winget_cache WHERE COALESCE(upgrade_args, '') != ''"),
          # 2.67.2 (audit 2026-12): cache entries without the catalog checksum (admin opt-in "Prüfsumme nicht verlangen")
          "cache_ignore_hash": v("SELECT COUNT(*) FROM winget_cache WHERE COALESCE(ignore_hash, 0) = 1")}
    try:  # 2.67.2: cache packages hidden in the package list because an own package covers the program (2.66.1)
        from . import deploy
        wg["cache_packages_covered"] = len(deploy.covered_cache_packages())
    except Exception as e:  # noqa: BLE001 - never stop the package
        wg["cache_packages_covered_error"] = type(e).__name__
    try:  # 2.63.0: outdated programs with exactly one / several own packages (counts only, at most 300 IDs checked)
        from . import deploy
        libn = [len(deploy.library_update_packages(r["w"])) for r in db.q(
            "SELECT DISTINCT lower(winget_id) w FROM software WHERE outdated=1 AND winget_id IS NOT NULL LIMIT 300")]
        wg["outdated_ids_with_own_package"] = sum(1 for n in libn if n == 1)
        wg["outdated_ids_with_several_own_packages"] = sum(1 for n in libn if n > 1)
    except Exception as e:
        wg["own_package_error"] = type(e).__name__
    cl = lambda expr: {str(r["k"]): r["n"] for r in db.q(  # noqa: E731
        f"SELECT {expr} k, COUNT(*) n FROM computers WHERE last_scan IS NOT NULL GROUP BY 1 ORDER BY n DESC LIMIT 15")}
    clients = {"powershell": cl("json_extract(extra, '$.ps_version')"), "language_mode": cl("json_extract(extra, '$.ps_language')"),
               "winget": cl("CASE WHEN COALESCE(json_extract(extra, '$.winget'), '') = '' THEN 'fehlt' ELSE 'vorhanden' END"),
               "os_build": cl("os_build"),
               # 2.48.2: what the scan learned since 2.40 - categories and counts only
               "os_edition": cl("json_extract(extra, '$.os_edition')"), "os_install_type": cl("json_extract(extra, '$.os_install_type')"),
               "os_esu": cl("json_extract(extra, '$.os_esu')"), "virtual": cl("COALESCE(NULLIF(json_extract(extra, '$.virtual'), ''), 'physisch')"),
               "entra_join": cl("COALESCE(NULLIF(json_extract(extra, '$.entra.join'), ''), 'nein')"),
               "mdm": cl("COALESCE(NULLIF(json_extract(extra, '$.entra.mdm'), ''), 'nein')"),
               "board_vendor": cl("json_extract(extra, '$.board.vendor')"),
               "office_c2r": cl("CASE WHEN json_extract(extra, '$.office_c2r') IS NULL THEN 'nein' ELSE 'ja' END"),
               "pending_reboot": cl("json_extract(extra, '$.pending_reboot')"), "secure_boot": cl("json_extract(extra, '$.secure_boot')"),
               "bios_mode": cl("json_extract(extra, '$.bios_mode')"), "smb1_server": cl("json_extract(extra, '$.smb1_server')"),
               "fast_startup": cl("json_extract(extra, '$.fast_startup')")}
    from . import gphistory, tools
    gp: dict = gphistory.stats()
    for v_ in gp.values():
        if v_.get("last_error"):
            v_["last_error"] = an(v_["last_error"])
    tl = db.q("SELECT type, script FROM tools")
    tool_info = {"by_type": dict(collections.Counter(r["type"] for r in tl)),
                 # 2.46.1: gpupdate lines that would still wait for "log off/restart?" - must stay 0
                 "gpupdate_unanswered": sum(1 for r in tl if r["type"] in ("cmd", "powershell")
                                            and tools.gpupdate_no(r["script"], r["type"]) != r["script"])}
    return {"since": since, "scan_errors_by_area": scan_errors, "winget": wg, "clients": clients,
            "group_policy_since_start": gp, "tools": tool_info}


def _update_status():
    """2.44.3: update status at a glance - Microsoft data, statuses, Office channels/versions (no computer names)."""
    from . import updstatus
    st = lambda k: db.val("SELECT value FROM settings WHERE key=?", (k,))  # noqa: E731
    out = {"grace_days": db.setting("update_grace_days"), "microsoft": bool(db.setting("update_msrc")),
           "at": st("update_status_at"), "msrc_builds": st("update_status_msrc"), "office_channels": st("update_status_office"),
           "windows": {str(r["s"]): r["n"] for r in db.q("SELECT win_update s, COUNT(*) n FROM computers GROUP BY 1")},
           "office": {str(r["s"]): r["n"] for r in db.q("SELECT office_update s, COUNT(*) n FROM computers GROUP BY 1")},
           "windows_builds": {f"{r['os_build']}": r["n"] for r in db.q(
               "SELECT os_build, COUNT(*) n FROM computers WHERE os_build IS NOT NULL GROUP BY 1 ORDER BY n DESC LIMIT 20")}}
    inst: dict = {}
    for c in db.q("SELECT id, extra FROM computers"):
        try:
            for o in updstatus.office_installs(c):
                k = f"{o['product']} | {o['channel']} | {o['version']}"
                inst[k] = inst.get(k, 0) + 1
        except Exception:  # noqa: BLE001
            pass
    out["office_installations"] = dict(sorted(inst.items(), key=lambda x: -x[1])[:30])
    try:
        ms = json.loads(st("update_office_ms") or "{}")
        out["office_microsoft"] = {ch: e.get("latest") for ch, e in (ms.get("channels") or {}).items()}
    except ValueError:
        pass
    out["refs"] = db.q("SELECT kind, key, MAX(value) top, COUNT(*) n, MAX(released) last, GROUP_CONCAT(DISTINCT source) src "
                       "FROM update_refs GROUP BY kind, key ORDER BY kind, key LIMIT 60")
    return out


def _per_version(logs, targets):
    """Per version: warnings/errors in the log and results of the deployments."""
    out = collections.OrderedDict()
    for r in logs:
        v = out.setdefault(r["version"], {"log_warn": 0, "log_error": 0, "targets_success": 0, "targets_failed": 0})
        if r["level"] == "WARN":
            v["log_warn"] += 1
        elif r["level"] == "ERROR":
            v["log_error"] += 1
    for r in targets:
        v = out.setdefault(r["version"], {"log_warn": 0, "log_error": 0, "targets_success": 0, "targets_failed": 0})
        if r["status"] == "success":
            v["targets_success"] += 1
        elif r["status"] == "failed":
            v["targets_failed"] += 1
    return out


def _readme(days, anon, since):
    return f"""POCKET KNIFE – Diagnosepaket
Version {config.VERSION}, erstellt {util.now()}, Zeitraum: {f"letzte {days} Tage" if isinstance(days, int) else days} (ab {since})
Anonymisiert: {"ja" if anon else "NEIN – enthält echte Namen und Adressen"}

Versionen
  Jede Zeile in protokoll.csv, bereitstellungen.csv, scans.csv, fehler.txt und fehlgeschlagen.json trägt die Version,
  unter der sie entstanden ist. statistik.json enthält „zeitraum“ (alles) und „aktuelle_version“ (nur seit dem Start
  der laufenden Version) – ein Fehler, der nur unter einer älteren Version auftrat, ist vermutlich behoben:
  in aenderungen.md und behobene_fehler.txt nachsehen.

Dateien
  versionen.json       Versionsgeschichte (ab wann welche Version lief), Versionen im Zeitraum
  aenderungen.md       Änderungen von der ältesten Version im Zeitraum bis heute
  behobene_fehler.txt  Behobene Fehler, die der Selbsttest bei jeder Version prüft
  umgebung.json        Version, Umgebung, Zähler, Zustand der Hintergrundaufgaben (ohne Kennwörter/Schlüssel),
                       Verbindungsart zum AD (LDAPS oder ohne Zertifikat: Kerberos/NTLM)
  einstellungen.json   Einstellungen (ohne Kennwörter, Keytab, Schlüssel; eigene Texte wie Etiketten-Fußzeile nur als Länge)
  statistik.json       Bereitstellungen und Scans im Zeitraum: Ergebnisse, Exitcodes, häufigste Fehler, Dauer,
                       Ketten (mehrere Pakete nacheinander: Anzahl, übersprungene Ziele, wartende Ziele),
                       Änderungen im Texteditor des Repositorys (Anzahl, Dateien, Kodierung – nie Inhalte),
                       per Hochladen ersetzte benutzte Dateien (Anzahl, betroffene Pakete),
                       nach Rückfrage gelöschte Dateien aus Paketordnern, Anzahl zusätzlicher Dateitypen,
                       Pakete mit ein- bzw. ausgeschalteter Bruchprüfung,
                       vom Dateiserver beendete und erneuerte SMB-Sitzungen,
                       Pakete mit Benachrichtigung immer/nie, Ergebnisse der Benachrichtigungen je Code seit dem Start, ein- und ausgeschaltete Ausnahmen,
                       Hinweise zu eigenem PowerShell-Code (Prüfungen, Funde je Art inkl.
                       Select-Object -First – nie der Code),
                       abgestürzte Programme in Schritten/Tools (Anzahl, davon „Fenster als SYSTEM“,
                       davon mit ausstehendem Neustart),
                       Prüfmodus PowerShell-Protokoll (an/aus, Aufrufe und Einträge 4100/4104 und
                       Abstürze je POCKET-KNIFE-Funktion),
                       eigener Code mit PowerShell-Hinweisen (Anzahl Scanner/Tools/Pakete, Hinweise je Art),
                       Updatesperre (Prüfungen: geöffnet/frei/unbekannt/Fehler, ignorierte Hintergrund-Prozesse, zurückgestellte Ziele,
                       längste Wartezeit, Einstellungen, Nutzung in Paketen und Zeitplänen; ab 2.68.19 lokal für den
                       nächsten Start abgelegte Updates: Anzahl, Größe, Alter, Ergebnisse, veränderte Dateien,
                       Gründe ohne Ablage; ab 2.68.20 welche Teile des Verzeichnisses
                       der Verarbeitungstätigkeiten ausgefüllt sind – ohne Inhalte – nur Anzahlen),
                       gelbes Warnzeichen (wie viele Scanner/Tools/Scanprofile/Sammlungen/Pakete es tragen,
                       Gründe nach Art, Exporte/Importe von Tools, Scannern, Profilen, Sammlungen – nur Anzahlen),
                       zuletzt geöffnete Computer (wie viele Benutzer die Reiter nutzen),
                       AD-Sammlungen (Anzahl OUs/Gruppen, ohne Kennung, nicht mehr im AD, aber verwendet – nur Anzahlen),
                       angepasste Übersicht (wie viele Benutzer, eigene Kacheln, ausgeblendete Einträge – nur Anzahlen),
                       Etikettendruck (Anzahl Druckaufträge im Zeitraum, ob eine zentrale Fußzeile gesetzt ist –
                       nicht ihr Text; Etikettengröße, Etikettendrucker je Typ und Anschluss, direkte Drucke und
                       Fehlschläge – nie Namen oder Adressen)
  powershell_protokoll.txt  Bericht des Prüfmodus: was POCKET KNIFE in den PowerShell-Protokollen der
                       Computer ausgelöst hat (Funktion, Meldung, Fehler-ID) – Namen ersetzt
  leistung.json        Rechenlast und Lastspitzen, Dauer der wichtigsten Abfragen, langsamste Sammlungen, größte Felder
                       (nur Feldnamen und Größen, keine Inhalte)
  update_status.json   Update-Status: Microsoft-Abgleich, Stände je Status, Office-Installationen je Produkt/Kanal/Version
                       leistung.json enthält außerdem: Dauer jeder Seite seit dem Start, Größe der Scan-Ergebnisse je Bereich,
                       Datenbank je Tabelle, Fernsitzungen, Hintergrundaufgaben und tägliche Läufe (mit Fehlern)
  inventar.json        Scan-Fehler je Bereich, winget-Zuordnung (mit winget-Cache-Einträgen und solchen mit Upgrade-Schaltern bzw. eigenen Schritten bzw. Entfernen einer anderen Installationsart, Programmen, die auf einem Rechner doppelt installiert sind, ab 2.68.22 Bereitstellungen, in denen eine ältere Zweitinstallation entfernt wurde, vom Installer zurückgelassenen und beendeten Programmen, über den Hersteller zugeordneten Programmen, dem letzten Neuabgleich nach einem Update, Programmen mit 32- und 64-Bit-Fassung auf einem Rechner, abgelösten winget-IDs je Architektur, Cache-Einträgen mit 32-Bit-Installer, Cache-Prüfungen direkt nach neuem winget-Katalog, Cache-Erkennungen mit Produktlinie, erzwungenen Bereitstellungen, Bereitstellungen „Bei Heartbeat“ und ihren wartenden Zielen, unvollständigen (z. B. importierten) Zeitplänen, als „bereits installiert“ übersprungenen Zielen, veralteten Programmen mit einem oder mehreren eigenen Paketen, winget-Zeitplänen mit/ohne eigene Pakete und zurückgesetzten Verläufen), Clients (PowerShell-Version, Sprachmodus, winget, Edition,
                       ESU, Entra/MDM, Virtualisierung, Office Klick-und-Los, Secure Boot, SMB1 … – nur Anzahlen),
                       Gruppenrichtlinien-Verlauf und gpresult seit dem Start (Aufrufe, Fehler, Dauer, Auswertungsqualität),
                       Tools (je Typ, gpupdate-Zeilen ohne Antwort)
  zeitplaene.json      Je Zeitplan: Ziele nach Status und häufigste Meldungen; bei winget-Updates, was ein Lauf jetzt
                       aktualisieren würde (je winget-ID, mit welchem Paket) und was mit welchem Grund ausgelassen wird
                       (Wartezeit, Fehlversuche, läuft gerade, nicht freigegeben, Zuordnung nicht eindeutig …; Beispiele
                       mit Computer-Platzhalter und winget-ID)
  protokoll.csv        Protokoll des Zeitraums (höchstens {MAX_LOG_ROWS} Einträge, neueste zuerst)
  fehler.txt           Warnungen und Fehler mit technischen Details
  bereitstellungen.csv Ziele der Bereitstellungen im Zeitraum (mit Kette: chain_id, Position/Länge)
  fehlgeschlagen.json  Fehlgeschlagene Ziele mit Schrittergebnissen und gekürzter Ausgabe
  nicht_aktualisiert.json  Ziele, die als erfolgreich/übersprungen endeten („bereits installiert“, „keine passende
                       Aktualisierung“), deren Programm das Inventar danach aber immer noch als veraltet zeigt –
                       mit gekürzter Ausgabe und allen installierten Fassungen des Programms auf dem Rechner
                       (Name, Version, Architektur, Zuordnung, Uninstall-Schlüssel)
  scans.csv            Scan-Verlauf im Zeitraum

{"Anonymisierung: Rechner-, Benutzer-, Server- und Gruppennamen, Domäne, AD-Pfade, IP-, MAC- und Mail-Adressen sind durch "
 "Platzhalter ersetzt (PC-001, USER-01, SRV-001, 10.99.x.y …). Sie bleiben in jedem Paket gleich. -LANG = Name länger als "
 "15 Zeichen, -UML = Umlaut/Sonderbuchstabe, -SZ = Sonderzeichen. Paket-, Software- und Sammlungsnamen bleiben lesbar. "
 "Die Zuordnung liegt nur auf Ihrem Server (Einstellungen → Wartung → Diagnosepaket)." if anon else ""}
Nichts davon wird automatisch verschickt.
"""


def build(days=7, anonymize=True, user=None):
    """ZIP as bytes. days: 1–30, 0 = since the last update. Only one package at a time."""
    with _build_lock:
        return _build(days, anonymize, user)


def _build(days, anonymize, user):
    hist = history()
    vat = _VersionAt(hist)
    days = int(7 if days is None else days)
    if days <= 0:  # 0 = since the start of the running version (at most DAYS_MAX days)
        since = max(hist[-1]["started_at"] if hist else util.ago(days=DAYS_MAX), util.ago(days=DAYS_MAX))
        label = "seit-update"
    else:
        days = min(DAYS_MAX, days)
        since = util.ago(days=days)
        label = f"{days}T"
    cur_start = hist[-1]["started_at"] if hist else since
    an = Anonymizer(anonymize)
    an.learn()
    logs = db.q("SELECT l.ts, l.level, l.category, l.message, l.username, c.name AS computer FROM logs l "
                "LEFT JOIN computers c ON c.id = l.computer_id WHERE l.ts >= ? ORDER BY l.id DESC LIMIT ?", (since, MAX_LOG_ROWS))
    for r in logs:
        r["message"] = an(r["message"])
        if anonymize and r["username"]:
            pre = re.match(r"^(Kiosk|Zeitplan|Regel|Tool):\s*", r["username"], re.I)
            r["username"] = (pre.group(0) if pre else "") + an.alias("user", _user_part(r["username"]))
        r["computer"] = an.alias("computer", r["computer"]) if anonymize and r["computer"] else r["computer"]
        r["version"] = vat(r["ts"])
    errors = [f"{r['ts']} [{r['version']}] {r['level']} [{r['category']}] {r['computer'] or ''} {r['message']}"
              for r in logs if r["level"] in ("WARN", "ERROR")]
    targets = db.q("""SELECT t.id, t.deployment_id, d.name AS deployment, d.source, d.chain_id, d.chain_pos, d.chain_len, d.created_by,
                             t.computer_id, d.package_id, d.package_json,
                             t.computer_name, t.status, t.exit_code,
                             t.message, t.started_at, t.finished_at, t.steps, t.output, d.created_at
                      FROM deployment_targets t JOIN deployments d ON d.id = t.deployment_id
                      WHERE COALESCE(t.finished_at, t.started_at, d.created_at) >= ? ORDER BY t.id DESC LIMIT ?""", (since, MAX_TARGETS))
    failed = []
    for r in targets:
        r["version"] = vat(r["started_at"] or r["created_at"])
        if anonymize:
            r["computer_name"] = an.alias("computer", r["computer_name"]) if r["computer_name"] else r["computer_name"]
        # even without anonymization through an(): passwords in command lines are always masked
        r["created_by"], r["message"], r["deployment"] = an(r["created_by"]), an(r["message"]), an(r["deployment"])
        if r["status"] == "failed":
            try:
                steps = json.loads(r["steps"] or "[]")
            except ValueError:
                steps = []
            steps = [x for x in steps if isinstance(x, dict)] if isinstance(steps, list) else []
            for s in steps:
                s.pop("output", None)
                for k, v in list(s.items()):
                    if isinstance(v, str) and k not in ("phase", "type", "status", "run_as", "started", "finished", "sid"):
                        s[k] = an(v)  # title (first command line, paths), message …
            failed.append({k: r[k] for k in ("version", "deployment_id", "deployment", "source", "chain_pos", "chain_len", "computer_name", "exit_code", "message",
                                              "started_at", "finished_at")} | {"steps": steps, "output_tail": an((r["output"] or "")[-MAX_OUTPUT:])})
    try:
        not_updated = _not_updated(targets, an, anonymize)
    except Exception as e:  # noqa: BLE001 - the package itself must always work
        not_updated = [{"error": an(str(e))[:500]}]
    for r in targets:
        r.pop("package_json", None)
    scans = db.q("""SELECT h.ts, c.name AS computer, h.status, h.duration_ms, h.profile_name, h.error, h.warnings FROM scan_history h
                    LEFT JOIN computers c ON c.id = h.computer_id WHERE h.ts >= ? ORDER BY h.id DESC LIMIT 20000""", (since,))
    for r in scans:
        r["version"] = vat(r["ts"])
        if anonymize:
            r["computer"] = an.alias("computer", r["computer"]) if r["computer"] else r["computer"]
        r["error"], r["warnings"], r["profile_name"] = an(r["error"]), an(r["warnings"]), an(r["profile_name"])
    # First anonymize messages, then aggregate numbers; separately: whole period / running version only
    stats = {"zeitraum": _stats(since, an),
             "aktuelle_version": {"version": config.VERSION, "seit": max(cur_start, since), "update_im_zeitraum": cur_start > since,
                                  **_stats(max(cur_start, since), an)},
             "je_version": _per_version(logs, targets)}
    in_period = sorted({r["version"] for r in logs} | {r["version"] for r in targets} | {config.VERSION},
                       key=lambda v: next((h["started_at"] for h in hist if h["version"] == v), "0" if v.startswith("vor") else "9"))
    oldest = next((v for v in in_period if not v.startswith("vor") and v != "?"), config.VERSION)
    versions = {"aktuell": config.VERSION, "laeuft_seit": cur_start if hist else None, "im_zeitraum": in_period,
                "geschichte": hist,
                "hinweis": "Einträge vor der ersten bekannten Version: „vor X“ (Versionsgeschichte wird seit 2.22 geführt, "
                           "ältere Starts aus dem Protokoll nachgetragen, soweit es noch reicht)."}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        z.writestr("LIESMICH.txt", _readme(days if days > 0 else "seit dem Update", anonymize, since))
        z.writestr("versionen.json", json.dumps(versions, ensure_ascii=False, indent=1, default=str))
        z.writestr("aenderungen.md", _changelog(oldest))
        z.writestr("behobene_fehler.txt", _fixed_list())
        z.writestr("umgebung.json", json.dumps(_environment(an), ensure_ascii=False, indent=1, default=str))
        z.writestr("einstellungen.json", json.dumps(_settings(an), ensure_ascii=False, indent=1, default=str))
        z.writestr("statistik.json", json.dumps(stats, ensure_ascii=False, indent=1, default=str))
        for fname, fn in (("leistung.json", lambda: _performance(an)), ("update_status.json", _update_status),
                          ("inventar.json", lambda: _inventory_info(since, an)),
                          ("zeitplaene.json", lambda: _schedules_info(an, anonymize))):
            try:
                z.writestr(fname, json.dumps(fn(), ensure_ascii=False, indent=1, default=str))
            except Exception as e:  # noqa: BLE001 - the package itself must always work
                z.writestr(fname, json.dumps({"error": an(str(e))[:500]}, ensure_ascii=False))
        z.writestr("protokoll.csv", _csv(logs, ["ts", "version", "level", "category", "computer", "username", "message"]))
        z.writestr("fehler.txt", "\n".join(errors) or "Keine Warnungen oder Fehler im Zeitraum.\n")
        z.writestr("powershell_protokoll.txt", _pscheck_report(an, anonymize))
        z.writestr("bereitstellungen.csv", _csv(targets, ["version", "deployment_id", "deployment", "source", "chain_id", "chain_pos", "chain_len",
                                                          "created_by", "computer_name", "status", "exit_code", "message", "started_at", "finished_at"]))
        z.writestr("fehlgeschlagen.json", json.dumps(failed, ensure_ascii=False, indent=1, default=str))
        z.writestr("nicht_aktualisiert.json", json.dumps(not_updated, ensure_ascii=False, indent=1, default=str))
        z.writestr("scans.csv", _csv(scans, ["ts", "version", "computer", "status", "duration_ms", "profile_name", "error", "warnings"]))
    an.flush()  # remember new placeholders permanently (lookup, same placeholders in the next package)
    from . import pklog
    pklog.info("system", f"Diagnosepaket erstellt ({f'{days} Tage' if days > 0 else 'seit dem Update'}, {'anonymisiert' if anonymize else 'nicht anonymisiert'}).", user=user)
    return buf.getvalue(), f"pocketknife-diagnose-{config.VERSION}-{util.now()[:10]}-{label}{'-anonym' if anonymize else ''}.zip"


MAX_NOT_UPDATED = 200


def _winget_ids_of(r):
    """winget IDs a deployment updates: winget steps in the snapshot, or the winget-cache package it ran."""
    ids = set()
    try:
        pkg = json.loads(r.get("package_json") or "{}")
    except ValueError:
        pkg = {}
    if isinstance(pkg, dict):
        if pkg.get("winget_id"):
            ids.add(str(pkg["winget_id"]).lower())
        st = pkg.get("steps")
        for sec in (st.values() if isinstance(st, dict) else []):
            for s in (sec if isinstance(sec, list) else []):
                if isinstance(s, dict) and s.get("winget_id"):
                    ids.add(str(s["winget_id"]).lower())
    if r.get("package_id"):
        w = db.val("SELECT winget_id FROM winget_cache WHERE package_id=?", (r["package_id"],))
        if w:
            ids.add(str(w).lower())
    return ids


def _not_updated(targets, an, anonymize):
    """2.68.10: targets that ended as success/skipped ("Bereits installiert", "keine passende Aktualisierung") while
    the inventory still shows the program as outdated afterwards - they never show up among the failed ones.
    With the output tail and every installed version of the program on that computer."""
    from . import deploy
    out: list = []
    seen = set()
    for r in targets:
        if r["status"] not in ("success", "skipped") or not r.get("computer_id"):
            continue
        for wid in sorted(_winget_ids_of(r)):
            if (r["computer_id"], wid) in seen:
                continue  # newest target per computer and program (targets come newest first)
            seen.add((r["computer_id"], wid))
            rows = db.q("""SELECT name, version, arch, hive, product_code, winget_id, winget_sure, winget_latest, outdated
                           FROM software WHERE computer_id=? AND lower(winget_id)=?""", (r["computer_id"], wid))
            if not any(x["outdated"] for x in rows):
                continue
            out.append({"version": r.get("version"), "deployment_id": r["deployment_id"], "deployment": r["deployment"],
                        "source": r["source"], "computer_name": r["computer_name"], "status": r["status"],
                        "exit_code": r["exit_code"], "message": r["message"], "finished_at": r["finished_at"],
                        "winget_id": wid,
                        "installed": [{"name": an(x["name"]), "version": x["version"], "arch_name": deploy.name_arch(x["name"]),
                                       "arch_registry": x["arch"], "hive": x["hive"], "uninstall_key": an(x["product_code"]),
                                       "winget_sure": x["winget_sure"], "latest": x["winget_latest"], "outdated": x["outdated"]}
                                      for x in rows],
                        "output_tail": an((r["output"] or "")[-MAX_OUTPUT:])})
            if len(out) >= MAX_NOT_UPDATED:
                return out
    return out


def _schedules_info(an, anonymize):
    """2.67.1: what the schedules do and WHY something is left out (the reasons are not stored, they are worked out
    like the preview does). Computers as placeholders when anonymized; winget IDs are public catalog IDs."""
    from . import deploy, schedules
    out = []
    for s in schedules.all_schedules():
        e = {"id": s["id"], "name": an(s["name"]), "kind": s["kind"], "enabled": bool(s.get("enabled")),
             "triggers": [t.get("type") for t in (s.get("triggers") or []) if isinstance(t, dict) and t.get("enabled", True)],
             "window": bool((s.get("window") or {}).get("enabled")),
             "options": {k: (s.get("options") or {}).get(k) for k in ("retry_wait_hours", "max_attempts", "in_use_wait", "offline")},
             "targets_status": {str(r["status"]): r["n"] for r in db.q(
                 "SELECT status, COUNT(*) n FROM schedule_targets WHERE schedule_id=? GROUP BY status", (s["id"],))},
             "target_messages": collections.Counter(_norm_msg(an(r["message"])) for r in db.q(
                 "SELECT message FROM schedule_targets WHERE schedule_id=? AND message IS NOT NULL AND message != ''",
                 (s["id"],))).most_common(15)}
        if s["kind"] == "winget":
            try:
                why: dict = {}
                cands = schedules.winget_candidates(s, online_only=False, why=why)
                names = {r["id"]: r["name"] for r in db.q("SELECT id, name FROM computers")}
                reasons = collections.Counter(str(v).split("|")[0] for v in why.values())
                e["winget"] = {
                    "mode": (s.get("winget") or {}).get("mode"), "own_packages": (s.get("winget") or {}).get("own_packages", True),
                    "would_update": {wid: len(c) for wid, c in sorted(cands.items())},
                    "package_choice": {wid: (deploy.update_choice(wid, (s.get("winget") or {}).get("own_packages", True))[1] or "standard")
                                       for wid in sorted(cands)},
                    "left_out_reasons": dict(reasons.most_common()),
                    "left_out_programs": dict(collections.Counter(w for (_c, w) in why).most_common(40)),
                    "left_out_examples": [{"computer": an.alias("computer", names.get(c, "?")) if anonymize else names.get(c, "?"),
                                           "winget_id": w, "reason": str(r).split("|")[0],
                                           "until": str(r).split("|")[1] if "|" in str(r) else None}
                                          for (c, w), r in list(why.items())[:150]],
                }
            except Exception as ex:  # noqa: BLE001 - the package must always work
                e["winget"] = {"error": an(str(ex))[:300]}
        out.append(e)
    return {"hinweis": "Je Zeitplan: Ziele nach Status, häufigste Meldungen, bei winget-Updates was ein Lauf jetzt "
                       "aktualisieren würde, mit welchem Paket, und was mit welchem Grund ausgelassen wird.",
            "zeitplaene": out}


def lookup(alias):
    """Placeholder → real name (only in the UI, for administrators)."""
    _ensure()
    a = (alias or "").strip()
    rows = db.q("SELECT kind, real, alias FROM diag_alias WHERE lower(alias)=lower(?) OR lower(alias) LIKE lower(?)",
                (a, a + "-%"))
    return [{"kind": r["kind"], "real": r["real"], "alias": r["alias"]} for r in rows]


def mapping_csv():
    _ensure()
    rows = db.q("SELECT kind, alias, real, created FROM diag_alias ORDER BY kind, alias")
    return _csv(rows, ["kind", "alias", "real", "created"])
