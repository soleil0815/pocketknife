"""Active Directory / Samba over LDAPS: logon, group check, computer sync.

The certificate of each domain controller is trusted on first contact (TOFU) and compared BEFORE the
password is sent. On change: log (default) or reject (setting "strikt" (strict)).
With PK_LDAP_CA_FILE, the check is made against the domain's CA instead.

2.61.0: DCs without a certificate (Windows domains without a CA): connection type "sasl" - port 389, SASL
GSS-SPNEGO bind (Kerberos, otherwise NTLM) with an encryption layer for everything after the bind (sign and seal).
The traffic is encrypted, but without a certificate the DC's identity is not checked like a pinned certificate;
strict check = Kerberos only (no NTLM fallback).
"""
import datetime
import hashlib
import json
import os
import re
import ssl
import struct
import threading
import time
import uuid

from ldap3 import ANONYMOUS, FIRST, LEVEL, NONE, SASL, SIMPLE, SUBTREE, Connection, Server, ServerPool, Tls
from ldap3.operation.bind import bind_operation
from ldap3.utils.conv import escape_filter_chars

from . import config, db, guard, kerberos, pklog, util


class ADError(Exception):
    pass


class GroupConfigError(ADError):
    """Group not found or ambiguous - a configuration issue, not an AD outage."""


CA_FILE = config._env("PK_LDAP_CA_FILE").strip()  # optional: the domain's CA (PEM) - then a real certificate check is made


SECURITY_MODES = ("ldaps", "sasl")
SECURITY_LABELS = {"ldaps": "LDAPS – mit Zertifikat des Domänencontrollers (Port 636)",
                   "sasl": "Ohne Zertifikat – Kerberos/NTLM-verschlüsselt (Port 389)"}


def security(value=None):
    """Connection type: setting "ldap_security" (UI) before PK_LDAP_SECURITY (.env), default LDAPS."""
    m = str(value if value is not None else (db.setting_raw("ldap_security") or config.LDAP_SECURITY or "ldaps")).strip().lower()
    return m if m in SECURITY_MODES else "ldaps"


def port(mode=None):
    """Effective port: PK_LDAP_PORT if set - but 636 is never plain LDAP, so without certificate it becomes 389."""
    mode = security(mode) if mode else security()
    p = config.LDAP_PORT_ENV
    if mode == "sasl":
        return 389 if (not p or p == 636) else p
    return p or 636


def label(mode=None):
    return "LDAPS" if security(mode) == "ldaps" else "LDAP"


def _pool(mode=None):
    mode = security(mode) if mode else security()
    if mode == "sasl":
        servers = [Server(h, port=port(mode), use_ssl=False, get_info=NONE, connect_timeout=8) for h in config.LDAP_SERVERS]
    else:
        if CA_FILE:
            tls = Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=CA_FILE)
        else:
            tls = Tls(validate=ssl.CERT_NONE)
        servers = [Server(h, port=port(mode), use_ssl=True, tls=tls, get_info=NONE, connect_timeout=8)
                   for h in config.LDAP_SERVERS]
    if not servers:
        raise ADError("Kein LDAP-Server konfiguriert (PK_LDAP_SERVERS / PK_DOMAIN).")
    return ServerPool(servers, FIRST, active=2, exhaust=60)


def _fingerprints():
    """{server: fingerprint} - one certificate of its own per domain controller."""
    raw = db.setting_raw("ldap_cert_fingerprints") or ""
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


def _check_fingerprint(c):
    """Before sending the password: compare the DC's certificate with the stored one (trust on first use).
    Strict (setting ldap_cert_strict): abort on change; otherwise log and accept.
    With PK_LDAP_CA_FILE, TLS itself checks against the CA - then only logging is done."""
    strict = bool(db.setting("ldap_cert_strict")) and not CA_FILE
    try:
        sock = c.socket
        der = sock.getpeercert(binary_form=True) if sock else None
        host = (c.server.host if c.server else "") or "?"
    except Exception:
        der, host = None, "?"
    if not der:
        if strict:  # strict means: no password goes out without a verified certificate
            raise ADError("Das LDAPS-Zertifikat des Domänencontrollers ließ sich nicht lesen – Verbindung abgelehnt (strikte Prüfung).")
        return
    fp = hashlib.sha256(der).hexdigest().upper()
    fp = ":".join(fp[i:i + 2] for i in range(0, len(fp), 2))
    known = _fingerprints()
    olds = _fp_list(known.get(host))
    if fp in olds:
        return
    old = ", ".join(olds)
    if old and strict:
        db.set_setting("ldap_cert_pending", json.dumps({"host": host, "fingerprint": fp, "old": old, "seen": util.now()}))
        pklog.error("ldap", f"LDAPS-Zertifikat von {host} hat sich geändert – Verbindung abgelehnt (strikte Prüfung). "
                            f"Alt: {old} Neu: {fp}. Unter Einstellungen → Verbindung & Konten prüfen und vertrauen.")
        raise ADError(f"Das LDAPS-Zertifikat von {host} hat sich geändert und wurde abgelehnt. Ein Administrator muss es "
                      f"unter Einstellungen → Verbindung & Konten bestätigen (Notfallzugang oder bestehende Sitzung).")
    if old:
        pklog.warn("ldap", f"LDAPS-Zertifikat von {host} hat sich geändert. Alt: {old} Neu: {fp}")
    else:
        pklog.info("ldap", f"LDAPS-Zertifikat von {host} automatisch vertraut: {fp}")
    # Audit 2.29: remember several certificates per name - behind the domain name often several DCs answer, each with its own
    # certificate; replacing would mean strict checking rejects at every switch (and admins turn it off)
    known[host] = (olds + [fp])[-FP_MAX:]
    db.set_setting("ldap_cert_fingerprints", json.dumps(known))
    db.set_setting("ldap_cert_fingerprint", fp)


FP_MAX = 16


def _fp_list(v):
    if isinstance(v, list):
        return [str(x) for x in v if x]
    return [str(v)] if v else []


def trust_pending():
    """Accept a new certificate confirmed by the administrator."""
    try:
        p = json.loads(db.setting_raw("ldap_cert_pending") or "{}")
    except ValueError:
        p = {}
    if not p.get("host"):
        return None
    known = _fingerprints()
    known[p["host"]] = (_fp_list(known.get(p["host"])) + [p["fingerprint"]])[-FP_MAX:]
    db.set_setting("ldap_cert_fingerprints", json.dumps(known))
    db.set_setting("ldap_cert_fingerprint", p["fingerprint"])
    db.set_setting("ldap_cert_pending", "")
    return p


def bind(user, password, result=None, mode=None, strict=None):
    """Returns a bound connection or None if the logon was rejected.
    If `result` is a dict, the server's LDAP response is stored in it. mode: connection type (default: the configured one);
    strict: strict check (default: the setting) - both only differ when a change is tested before saving."""
    if not password:
        return None
    mode = security(mode) if mode else security()
    if mode == "sasl":
        return _bind_sasl(user, password, result, strict)
    c = Connection(_pool(mode), user=user, password=password, authentication=SIMPLE,
                   auto_bind=False, raise_exceptions=False, receive_timeout=30)
    try:
        if not c.open() and c.closed:
            raise ADError("LDAPS-Verbindung fehlgeschlagen: " + str(c.result) + NO_CERT_HINT)
    except ADError:
        raise
    except Exception as e:
        raise ADError(f"LDAPS-Verbindung zu {', '.join(config.LDAP_SERVERS)}:{port(mode)} fehlgeschlagen: {e}{_hint(e)}")
    try:
        _check_fingerprint(c)  # BEFORE the bind - the password goes only to a known server
    except ADError:
        try:
            c.unbind()
        except Exception:
            pass
        raise
    try:
        ok = c.bind()
    except Exception as e:  # network errors (e.g. LDAPSocketReceiveError) come despite raise_exceptions=False
        try:
            c.unbind()
        except Exception:
            pass
        raise ADError(f"LDAPS-Verbindung unterbrochen: {e}{_hint(e)}")
    if not ok:
        if result is not None:
            result.update(c.result or {})
        c.unbind()
        return None
    return c


# 2.61.0: a DC without a certificate refuses the TLS handshake or does not listen on 636 at all - say what helps
NO_CERT_HINT = (" – Hat der Domänencontroller kein LDAPS-Zertifikat (z. B. Windows-Domäne ohne Zertifizierungsstelle)? "
                "Dann unter Einstellungen → Sicherheit „Ohne Zertifikat“ wählen oder in der .env "
                "PK_LDAP_SECURITY=sasl setzen.")


def _hint(e):
    low = str(e).lower()
    if any(x in low for x in ("refused", "reset by peer", "handshake", "ssl", "tls", "wrong version", "eof occurred",
                              "socket connection error", "verweigert", "no active server available")):
        return NO_CERT_HINT
    return ""


# --- Without certificate: SASL GSS-SPNEGO with sign and seal ---------------------------------------------------------
class _Sealed:
    """Socket wrapper after a SASL bind with a security layer (RFC 4752 / MS-NLMP): every LDAP message travels as
    4-byte length + encrypted token. ldap3 only uses sendall()/recv() for the traffic - everything else is passed through."""

    def __init__(self, sock, ctx):
        self._sock, self._ctx, self._buf = sock, ctx, b""
        self._lock = threading.Lock()  # wrap/unwrap keep sequence numbers - one message at a time

    def sendall(self, data):
        with self._lock:
            tok = self._ctx.wrap(bytes(data), encrypt=True).data
        self._sock.sendall(struct.pack(">I", len(tok)) + tok)

    def _read(self, n):
        out = b""
        while len(out) < n:
            d = self._sock.recv(n - len(out))
            if not d:
                return b""  # connection closed - ldap3 treats an empty read as the end
            out += d
        return out

    def recv(self, n):
        if not self._buf:
            head = self._read(4)
            if not head:
                return b""
            ln = struct.unpack(">I", head)[0]
            if ln > SEALED_MAX:
                raise OSError(f"LDAP: verschlüsseltes Paket zu groß ({ln} Bytes)")
            tok = self._read(ln)
            if len(tok) != ln:
                return b""
            with self._lock:
                self._buf = self._ctx.unwrap(tok).data  # raises if the MAC is wrong - nothing unchecked reaches ldap3
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def __getattr__(self, name):
        return getattr(self._sock, name)


SEALED_MAX = 64 * 1024 * 1024  # one SASL buffer at most (large group/computer searches stay far below)
_sasl_state = {"mech": "", "reason": "", "at": ""}  # last negotiated method - for the settings page and the diagnostics


def sasl_state():
    return dict(_sasl_state)


# Kerberos errors that concern the account/password: NOT fall back to NTLM (would count a second wrong logon on the DC)
_KRB_ACCOUNT = ((r"preauthentication failed", "data 52e"), (r"client\b[^,]*not found in kerberos database", "data 52e"),
                (r"credentials have been revoked", "credentials have been revoked"), (r"password has expired", "data 532"),
                (r"key has expired", "data 532"), (r"password incorrect", "data 52e"))


def _krb_error(e):
    """(account_code or None, short text) for a Kerberos error."""
    txt = str(e)
    low = txt.lower()
    for pat, code in _KRB_ACCOUNT:
        m = re.search(pat, low)
        if m:
            return code, m.group(0)
    m = re.search(r"Minor \(\d+\): ([^,]+)", txt) or re.search(r"Krb5Error ([^-]+)", txt)
    short = (m.group(1) if m else txt).strip()[:160]
    return None, short


def _req():
    import spnego
    return spnego.ContextReq.default | spnego.ContextReq.integrity | spnego.ContextReq.confidentiality


class _KrbSpnego:
    """SPNEGO (RFC 4178) around a pure Kerberos context: only the Kerberos mechanism is offered. pyspnego's "negotiate"
    would also offer NTLM and switch to it on its own if Kerberos fails - that must not happen with a working Kerberos."""

    def __init__(self, krb):
        from spnego._context import GSSMech
        self._k, self._mechs, self._mic_sent = krb, [GSSMech.kerberos.value], False

    @property
    def complete(self):
        return self._k.complete

    @property
    def negotiated_protocol(self):
        return "kerberos"

    def step(self, in_token=None):
        from spnego._spnego import NegState, NegTokenInit, NegTokenResp, pack_mech_type_list, unpack_token
        if in_token is None:
            return NegTokenInit(mech_types=self._mechs, mech_token=self._k.step()).pack()
        resp = unpack_token(in_token)
        if not isinstance(resp, NegTokenResp):
            raise ValueError("SPNEGO: unerwartete Antwort des Servers")
        if resp.neg_state == NegState.reject:
            raise ValueError("SPNEGO: vom Server abgelehnt")
        out = self._k.step(resp.response_token) if resp.response_token else None
        mic = None
        if resp.neg_state == NegState.request_mic and self._k.complete and not self._mic_sent:
            mic, self._mic_sent = self._k.sign(pack_mech_type_list(self._mechs)), True
        if out is None and mic is None:
            return None
        return NegTokenResp(response_token=out, mech_list_mic=mic).pack()

    def wrap(self, data, encrypt=True):
        return self._k.wrap(data, encrypt=encrypt)

    def unwrap(self, data):
        return self._k.unwrap(data)


def _bind_sasl(user, password, result=None, strict=None):
    import spnego
    strict = bool(db.setting("ldap_cert_strict")) if strict is None else bool(strict)
    c = Connection(_pool("sasl"), authentication=ANONYMOUS, auto_bind=False, raise_exceptions=False, receive_timeout=30)
    try:
        if not c.open() and c.closed:
            raise ADError("LDAP-Verbindung (Port 389) fehlgeschlagen: " + str(c.result))
    except ADError:
        raise
    except Exception as e:
        raise ADError(f"LDAP-Verbindung zu {', '.join(config.LDAP_SERVERS)}:{port('sasl')} fehlgeschlagen: {e}")
    host = (c.server.host if c.server else "") or ""

    def fail(desc, msg):
        if result is not None:
            result.update({"result": 49, "description": desc, "message": msg})
        _close(c)
        return None

    # 1. Kerberos first (DC proves its identity to the extent the KDC is genuine). Account errors end here - no
    #    second wrong logon through NTLM.
    krb_reason = ""
    if not kerberos.available()[0]:
        krb_reason = "Kerberos-Bibliotheken fehlen"
    elif kerberos.is_ip(host) or "." not in host:
        krb_reason = f"„{host}“ ist kein voller DC-Name (für Kerberos nötig, z. B. dc01.{config.DOMAIN or 'firma.local'})"
    else:
        try:
            if not os.environ.get("KRB5_CONFIG"):
                kerberos.setup()
            spnego.client(kerberos.principal(user), password, hostname=host, service="ldap", protocol="kerberos",
                          context_req=_req()).step()
        except Exception as e:
            code, short = _krb_error(e)
            if code:
                return fail("invalidCredentials", f"Kerberos: {short} ({code})")
            krb_reason = short
            if host.lower() == (config.DOMAIN or "").lower():
                krb_reason += f" – in PK_LDAP_SERVERS die vollen DC-Namen eintragen (z. B. dc01.{config.DOMAIN})"
    if krb_reason and strict:
        _close(c)
        raise ADError(f"Anmeldung ohne Zertifikat: Kerberos nicht möglich ({krb_reason}). Mit „strikt prüfen“ ist kein "
                      f"NTLM erlaubt – Ursache beheben oder die strikte Prüfung unter Einstellungen → Sicherheit "
                      f"ausschalten.")
    # 2. SASL GSS-SPNEGO bind. Kerberos works: SPNEGO with Kerberos as the ONLY mechanism - no NTLM token can leave, even if
    #    the second Kerberos exchange is disturbed (audit 2026-11: with "negotiate" pyspnego silently fell back to NTLM).
    #    Kerberos not possible (and not strict): Negotiate, i.e. NTLM.
    try:
        if not krb_reason:
            ctx = _KrbSpnego(spnego.client(kerberos.principal(user), password, hostname=host, service="ldap",
                                           protocol="kerberos", context_req=_req()))
        else:
            ctx = spnego.client(user, password, hostname=host or None, service="ldap", protocol="negotiate", context_req=_req())
        tok = ctx.step()
        for _round in range(8):
            req = bind_operation(c.version, SASL, None, None, "GSS-SPNEGO", tok)
            c.post_send_single_response(c.send("bindRequest", req, None))
            r = c.result or {}
            if r.get("result") == 14:  # saslBindInProgress
                tok = ctx.step(r.get("saslCreds"))
                continue
            break
        else:
            return fail("protocolError", "SASL: zu viele Runden")
    except ADError:
        raise
    except Exception as e:
        code, short = _krb_error(e)
        if code:
            return fail("invalidCredentials", f"{short} ({code})")
        _close(c)
        raise ADError(f"LDAP-Anmeldung ohne Zertifikat fehlgeschlagen ({host}): {short}")
    if r.get("result") != 0:
        if result is not None:
            result.update(r)
        _close(c)
        return None
    try:
        if r.get("saslCreds") and not ctx.complete:
            ctx.step(r["saslCreds"])  # Kerberos: the DC's answer (mutual authentication)
    except Exception as e:
        _close(c)
        raise ADError(f"Antwort des Domänencontrollers {host} ungültig ({_krb_error(e)[1]}) – Verbindung abgelehnt.")
    mech = str(ctx.negotiated_protocol or "")
    if not ctx.complete:
        _close(c)
        raise ADError(f"Der Domänencontroller {host} hat die Anmeldung nicht vollständig bestätigt – Verbindung abgelehnt.")
    if strict and mech != "kerberos":
        _close(c)
        raise ADError(f"Anmeldung ohne Zertifikat: es wurde {mech or '?'} statt Kerberos ausgehandelt – mit „strikt prüfen“ "
                      f"nicht erlaubt.")
    c.socket = _Sealed(c.socket, ctx)
    c.bound = True
    _note_mech(mech, krb_reason)
    return c


def _note_mech(mech, reason):
    changed = (mech, reason) != (_sasl_state["mech"], _sasl_state["reason"])
    _sasl_state.update(mech=mech, reason=reason, at=util.now())
    if changed:
        if mech == "kerberos":
            pklog.info("ldap", "AD-Verbindung ohne Zertifikat: Kerberos-verschlüsselt.")
        else:
            pklog.warn("ldap", f"AD-Verbindung ohne Zertifikat: NTLM-verschlüsselt (Kerberos nicht möglich: {reason or '?'}).")


def _close(c):
    try:
        c.unbind()
    except Exception:
        pass


def service_conn():
    if not config.ldap_configured():
        raise ADError("Dienstkonto/LDAP ist nicht konfiguriert.")
    try:
        guard.check()
    except PermissionError as e:
        raise ADError(str(e))
    res = {}
    c = bind(config.service_upn(), config.service_password(), res)
    if c is None:
        detail = f"{res.get('description', '')} {res.get('message', '')}".strip()
        text, _acc = guard.explain(detail)
        text = text or "Anmeldung des Dienstkontos am LDAP abgelehnt (Benutzer/Passwort prüfen)."
        guard.trip(text, "LDAP")
        raise ADError(text)
    return c


def _attr(entry, name, default=None):
    v = entry.get("attributes", {}).get(name)
    if isinstance(v, list):
        return v[0] if v else default
    return v if v not in (None, "") else default


def _raw(entry, name):
    v = entry.get("raw_attributes", {}).get(name)
    if isinstance(v, list):
        return v[0] if v else None
    return v


def _filetime(v):
    try:
        v = int(v)
        if v <= 0 or v >= 0x7FFFFFFFFFFFFFFF:
            return None
        utc = datetime.datetime(1601, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(microseconds=v // 10)
        return util.fmt(utc.astimezone().replace(tzinfo=None))
    except (TypeError, ValueError):
        return None


def _utc_offset():
    return datetime.datetime.now().astimezone().utcoffset() or datetime.timedelta(0)


def _gentime(v):
    try:
        s = str(v)[:14]
        dt = datetime.datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=datetime.timezone.utc)
        return util.fmt(dt.astimezone().replace(tzinfo=None))
    except (TypeError, ValueError):
        return None


def _search(c, base, flt, attrs):
    """Paged search. Aborts if the server reports an error - an incomplete result
    must never be taken as "computer disappeared" (raise_exceptions=False otherwise silently returns less)."""
    try:
        out = [e for e in c.extend.standard.paged_search(base, flt, SUBTREE, attributes=attrs,
                                                          paged_size=500, generator=True)
               if e.get("type") == "searchResEntry"]
    except ADError:
        raise
    except Exception as e:  # connection dropped in the middle of the search
        raise ADError(f"LDAP-Suche in {base} fehlgeschlagen: {e}")
    res = c.result or {}
    code = res.get("result")
    if code not in (0, None):
        raise ADError(f"LDAP-Suche in {base} unvollständig: {res.get('description') or code} {res.get('message') or ''}".strip())
    return out


# --- Logon ---------------------------------------------------------------
IN_CHAIN = "1.2.840.113556.1.4.1941"  # LDAP_MATCHING_RULE_IN_CHAIN (AD and Samba AD)


def norm_dn(dn):
    """Comparable form of a DN (case and spaces around , and = do not matter)."""
    return re.sub(r"\s*([,=+])\s*", r"\1", (dn or "").strip()).lower()


def _sid_str(raw):
    """Binary objectSid -> 'S-1-5-21-...'."""
    b = bytes(raw)
    auth = int.from_bytes(b[2:8], "big")
    subs = [int.from_bytes(b[8 + 4 * i:12 + 4 * i], "little") for i in range(b[1])]
    return "S-%d-%d" % (b[0], auth) + "".join("-%d" % x for x in subs)


def _find_groups(c, g, attrs=("distinguishedName",)):
    """Groups for a name: first by sAMAccountName (unique in the whole AD), only without a hit by cn (which is
    unique only per container). This way a same-named group in another OU cannot displace the real one."""
    esc = escape_filter_chars(g)
    res = _search(c, config.BASE_DN, f"(&(objectClass=group)(sAMAccountName={esc}))", list(attrs))
    if res:
        return res
    return _search(c, config.BASE_DN, f"(&(objectClass=group)(cn={esc}))", list(attrs))


def _group_dn(c):
    """Determine the canonical DN of the access group (name, sAMAccountName or DN)."""
    g = config.ACCESS_GROUP
    if "=" in g:
        c.search(g, "(objectClass=group)", "BASE", attributes=["distinguishedName"])
        hit = [e for e in (c.response or []) if e.get("type") == "searchResEntry"]
        if hit:
            return hit[0]["dn"]
        raise GroupConfigError(f"Zugriffsgruppe '{g}' wurde im AD nicht gefunden (DN prüfen).")
    res = _find_groups(c, g)
    if not res:
        raise GroupConfigError(f"Zugriffsgruppe '{g}' wurde im AD nicht gefunden.")
    if len({norm_dn(r["dn"]) for r in res}) > 1:
        # cn is unique only per container - a same-named group elsewhere must never grant access
        raise GroupConfigError(f"Zugriffsgruppe '{g}' ist mehrdeutig (mehrere Gruppen heißen so) – bitte in PK_ACCESS_GROUP den "
                      "vollständigen DN eintragen.")
    return res[0]["dn"]


def _member_of(c, dn, strict=False):
    c.search(dn, "(objectClass=*)", "BASE", attributes=["memberOf"])
    if strict:
        _strict_ok(c)
    for e in c.response or []:
        if e.get("type") == "searchResEntry":
            v = e["attributes"].get("memberOf") or []
            return v if isinstance(v, list) else [v]
    return []


def _primary_group_dn(c, user_entry, strict=False):
    """DN of the primary group (not in memberOf, e.g. Domain Users)."""
    try:
        rid = int(_attr(user_entry, "primaryGroupID", 0) or 0)
        sid = _raw(user_entry, "objectSid")
        if not rid or not sid:
            return None
        dom = _sid_str(sid).rsplit("-", 1)[0]
        res = _search(c, config.BASE_DN, f"(objectSid={dom}-{rid})", ["distinguishedName"])
        return res[0]["dn"] if res else None
    except Exception:
        if strict:
            raise
        return None


def _strict_ok(c):
    """Re-check of running sessions: a disturbed search (timeout, DC busy ...) is "not checkable",
    never "not a member" - otherwise a brief disturbance would log users out. 32 = object does not exist."""
    code = (c.result or {}).get("result")
    if code not in (0, None, 32):
        raise ADError(f"LDAP-Suche gestört: {(c.result or {}).get('description') or code}")


def is_member(c, user_entry, group_dn, strict=False):
    """Checks (also nested) membership. Returns (True/False, method)."""
    target = norm_dn(group_dn)
    user_dn = user_entry["dn"]
    # 1) Server-side over the whole chain (fast, AD and current Samba)
    try:
        c.search(user_dn, f"(memberOf:{IN_CHAIN}:={escape_filter_chars(group_dn)})", "BASE",
                 attributes=["distinguishedName"])
        if any(e.get("type") == "searchResEntry" for e in (c.response or [])):
            return True, "in-chain"
    except Exception:
        pass
    # 2) Client-side: memberOf recursively + primary group (works everywhere)
    mo = user_entry["attributes"].get("memberOf") or []
    queue = list(mo if isinstance(mo, list) else [mo])
    pg = _primary_group_dn(c, user_entry, strict)
    if pg:
        queue.append(pg)
    seen = set()
    depth = 0
    while queue and depth < 15:
        nxt = []
        for g in queue:
            gl = norm_dn(g)
            if gl == target:
                return True, f"rekursiv (Ebene {depth + 1})"
            if gl in seen:
                continue
            seen.add(gl)
            nxt.extend(_member_of(c, g, strict))
        queue = nxt
        depth += 1
    return False, "rekursiv"


# --- Kiosk: who may request software for their own computer? --------------------------------
def _lines(v):
    return [x.strip() for x in str(v or "").replace(";", "\n").splitlines() if x.strip()]


def kiosk_rules():
    """(groups, OUs) from the settings. Groups: name or DN (also nested); OUs: DN."""
    return _lines(db.setting("kiosk_groups")), _lines(db.setting("kiosk_ous"))


def _resolve_group(c, g, strict=False):
    """DN for name/DN - None if not found or ambiguous. strict: pass disturbances of the AD on as errors."""
    try:
        if "=" in g:
            c.search(g, "(objectClass=group)", "BASE", attributes=["distinguishedName"])
            hit = [e for e in (c.response or []) if e.get("type") == "searchResEntry"]
            return hit[0]["dn"] if hit else None
        res = _find_groups(c, g)
        if len({norm_dn(r["dn"]) for r in res}) != 1:
            return None  # not found or ambiguous (same cn in another container) -> never guess
        return res[0]["dn"]
    except Exception:
        if strict:
            raise
        return None


def resolve_group_strict(c, g):
    """Resolve a group uniquely -> (DN, SID); ADError with an understandable message for "not found" or "ambiguous".
    The SID stays with a group forever - a deleted group re-created with the same name does not inherit it."""
    g = str(g or "").strip()
    if "=" in g:
        c.search(g, "(objectClass=group)", "BASE", attributes=["distinguishedName", "objectSid"])
        res = [e for e in (c.response or []) if e.get("type") == "searchResEntry"]
    else:
        res = _find_groups(c, g, ("distinguishedName", "objectSid"))
    if not res:
        raise ADError(f"Gruppe „{g}“ wurde im AD nicht gefunden.")
    if len({norm_dn(r["dn"]) for r in res}) > 1:
        raise ADError(f"Gruppe „{g}“ ist mehrdeutig ({len(res)} Gruppen) – bitte den vollständigen DN eintragen.")
    raw = _raw(res[0], "objectSid")
    return res[0]["dn"], (_sid_str(raw) if raw else None)


def group_dn_by_sid(c, sid):
    """Current DN of a group for its SID (survives rename/move) - or None."""
    if not sid or not re.match(r"^S-1-[0-9-]+$", sid):
        return None
    res = _search(c, config.BASE_DN, f"(&(objectClass=group)(objectSid={sid}))", ["distinguishedName"])
    return res[0]["dn"] if len(res) == 1 else None


def kiosk_match(c, user_entry, strict=False, cache=None):
    """May this user use the kiosk? (Kiosk enabled and user in one of the OUs or groups)
    strict/cache: re-check of running sessions (disturbance -> error; resolve group DNs only once per pass)."""
    if not db.setting("kiosk_enabled"):
        return False
    groups, ous = kiosk_rules()
    udn = norm_dn(user_entry["dn"])
    for ou in ous:
        o = norm_dn(ou)
        if o and udn.endswith("," + o):
            return True
    for g in groups:
        if cache is not None and g in cache:
            gdn = cache[g]
        else:
            gdn = _resolve_group(c, g, strict=True) if strict else _resolve_group(c, g)
            if cache is not None:
                cache[g] = gdn
        if gdn and (is_member(c, user_entry, gdn, strict=True) if strict else is_member(c, user_entry, gdn))[0]:
            return True
    return False


def member_of_any(sam, groups):
    """Is the user (sAMAccountName) a member of one of these groups (name or DN, also nested)?
    True/False - or None if the AD cannot be checked right now (with the service account)."""
    groups = [g for g in (groups or []) if g]
    if not groups:
        return True
    try:
        c = service_conn()
    except Exception:
        return None
    try:
        found = _search(c, config.BASE_DN, f"(&(objectClass=user)(objectCategory=person)(sAMAccountName={escape_filter_chars(sam)}))",
                        ["distinguishedName", "memberOf", "primaryGroupID", "objectSid"])
        if not found:
            return False
        for g in groups:
            gdn = _resolve_group(c, g)
            if gdn and is_member(c, found[0], gdn)[0]:
                return True
        return False
    except Exception:
        return None
    finally:
        try:
            c.unbind()
        except Exception:
            pass


def authenticate(username, password, allow_kiosk=False):
    """Checks user + password + group membership using the user's own credentials.
    The service account is not needed for this - so the logon also works
    if the service account is locked. Role "admin" (access group) or - only with allow_kiosk - "kiosk"."""
    username = (username or "").strip()
    if not username or not password:
        raise ADError("Benutzername und Passwort angeben.")
    if "\\" in username:
        username = username.split("\\", 1)[1]
    if "@" in username:
        upn, sam = username, username.split("@", 1)[0]
    else:
        sam = username
        upn = f"{sam}@{config.DOMAIN}" if config.DOMAIN else sam
    res = {}
    uc = bind(upn, password, res)
    if uc is None:
        text, _acc = guard.explain(f"{res.get('description', '')} {res.get('message', '')}")
        if text and "gesperrt oder deaktiviert" in text:
            raise ADError("Ihr Benutzerkonto ist gesperrt oder deaktiviert.")
        if text and "gesperrt" in text:
            raise ADError("Ihr Benutzerkonto ist gesperrt.")
        if text and "deaktiviert" in text:
            raise ADError("Ihr Benutzerkonto ist deaktiviert.")
        if text and ("abgelaufen" in text or "geändert" in text):
            raise ADError("Ihr Passwort ist abgelaufen oder muss geändert werden.")
        raise ADError("Benutzername oder Passwort falsch.")
    try:
        # Who is really logged on? An entered name can match a different account as UPN than the same-named
        # sAMAccountName (e.g. after renames) - the session must belong to the account whose password was correct.
        bound = _whoami_sam(uc)
        # Audit 2026-11: with a trust, "ANDERE\\michael" signs in successfully - the session must never become the account
        # of the same name in OUR domain. Only accounts of the configured domain (PK_NETBIOS) are accepted.
        dom = _whoami_domain(uc)
        own = _own_netbios(uc) if dom else None
        if dom and own and dom.lower() != own.lower():
            raise ADError(f"Kein Zugriff: Das Konto gehört zur Domäne „{dom}“ – angemeldet werden nur Konten der Domäne "
                          f"„{own}“.")
        attrs = ["distinguishedName", "displayName", "sAMAccountName", "userPrincipalName", "memberOf",
                 "userAccountControl", "primaryGroupID", "objectSid"]
        if bound:
            found = _search(uc, config.BASE_DN, f"(&(objectClass=user)(objectCategory=person)"
                                                f"(sAMAccountName={escape_filter_chars(bound)}))", attrs)
        else:
            flt = (f"(&(objectClass=user)(objectCategory=person)(|(sAMAccountName={escape_filter_chars(sam)})"
                   f"(userPrincipalName={escape_filter_chars(upn)})))")
            found = _search(uc, config.BASE_DN, flt, attrs)
            by_upn = [x for x in found if str(_attr(x, "userPrincipalName", "") or "").lower() == upn.lower()]
            found = by_upn or [x for x in found if str(_attr(x, "sAMAccountName", "") or "").lower() == sam.lower()]
            if len(found) > 1:
                raise ADError("Benutzerobjekt nicht eindeutig (mehrere Konten passen) – bitte als DOMÄNE\\benutzer anmelden.")
        if not found:
            raise ADError("Benutzerobjekt nicht gefunden (Basis-DN prüfen).")
        e = found[0]
        group_err = None
        try:
            ok, how = is_member(uc, e, _group_dn(uc))
        except ADError as ge:
            group_err = ge
            ok, how = False, ""
        role, scope = "admin", None
        if not ok:
            # Kiosk logon: kiosk role before OU admin (there one wants software for one's own computer)
            tids = [] if allow_kiosk and kiosk_match(uc, e) else tenant_scope(uc, e)
            if tids:
                # OU admin: member of a tenant's AD group -> administration only for its computers
                scope, how = tids, "mandant"
            elif allow_kiosk and kiosk_match(uc, e):
                role, how = "kiosk", "kiosk"
            elif group_err is not None:
                raise group_err
            else:
                raise ADError("Kein Zugriff: Sie sind nicht Mitglied der Gruppe für POCKET KNIFE "
                              "(auch nicht über verschachtelte Gruppen) und keiner Mandanten-Gruppe.")
        return {"username": _attr(e, "sAMAccountName", sam), "display_name": _attr(e, "displayName", sam),
                "dn": e["dn"], "via": how, "role": role, "scope": scope}
    finally:
        uc.unbind()


def tenant_scope(c, user_entry):
    """IDs of the tenants in whose OU admin group the user is (also nested). Only tenants with a collection -
    without a collection there would be no computers (and never "all")."""
    ids = []
    for t in db.q("SELECT id, admin_group, admin_group_dn, admin_group_sid FROM tenants WHERE COALESCE(admin_group, '') != '' "
                  "AND collection_id IS NOT NULL ORDER BY id"):
        # Only the group determined uniquely at save time counts (SID; older states: DN) - never search by name again
        gdn = group_dn_by_sid(c, t.get("admin_group_sid")) if t.get("admin_group_sid") else t.get("admin_group_dn")
        if not gdn:
            continue
        try:
            if gdn and is_member(c, user_entry, gdn)[0]:
                ids.append(int(t["id"]))
        except Exception:
            continue
    return ids


_own_nb: dict = {}


def _own_netbios(c):
    """NetBIOS name of OUR domain: from the AD (crossRef in CN=Partitions with nCName = base DN), else PK_NETBIOS.
    Read from the directory so that a typo in PK_NETBIOS cannot lock everyone out."""
    if "v" in _own_nb:
        return _own_nb["v"]
    nb = None
    try:
        c.search("", "(objectClass=*)", search_scope="BASE", attributes=["configurationNamingContext"])
        conf = (c.response or [{}])[0].get("attributes", {}).get("configurationNamingContext") or ""
        conf = str(conf[0] if isinstance(conf, list) and conf else conf or "")
        if conf:
            c.search(f"CN=Partitions,{conf}", f"(&(objectClass=crossRef)(nCName={escape_filter_chars(config.BASE_DN)}))",
                     search_scope=LEVEL, attributes=["nETBIOSName"])
            for e in c.response or []:
                v = (e.get("attributes") or {}).get("nETBIOSName")
                if isinstance(v, list):
                    v = v[0] if v else None
                if v:
                    nb = str(v)
                    break
    except Exception:
        nb = None
    nb = nb or config.NETBIOS or None
    if nb:
        _own_nb["v"] = nb
    return nb


def _whoami_domain(c):
    """NetBIOS domain of the bound account from "Who am I?" (u:DOMAIN\\user) - or None."""
    try:
        w = str(c.extend.standard.who_am_i() or "").strip()
    except Exception:
        return None
    if w.lower().startswith("u:"):
        w = w[2:]
    return w.split("\\", 1)[0] or None if "\\" in w else None


def _whoami_sam(c):
    """sAMAccountName of the bound account (LDAP "Who am I?", RFC 4532) - or None if the server does not provide it."""
    try:
        w = c.extend.standard.who_am_i()
    except Exception:
        return None
    w = str(w or "").strip()
    if w.lower().startswith("u:"):
        w = w[2:]
    if "\\" in w:
        return w.split("\\", 1)[1] or None
    return None  # other forms (dn:...) - do not guess; then the exact match via UPN/sAMAccountName applies


_cfg_warned = {}


def check_sessions(items):
    """Re-check of running sessions in ONE pass (one connection of the service account, groups resolved only once).
    items: [(key, sAMAccountName, role)] -> {key: result}
      True       = main admin (access group) or kiosk still allowed
      [ids]      = OU admin of these tenants
      False      = account gone/disabled or in no matching group any more -> log out
      None       = cannot be checked right now (AD disturbed, service account protection) -> session stays, check again soon
    A disturbance never counts as "not a member". "Access group missing/ambiguous", on the other hand, is a configuration issue:
    then nobody is main admin (as at logon) - the tenant groups are still checked."""
    items = list(items)
    if not items:
        return {}
    try:
        c = service_conn()
    except Exception:
        return {k: None for k, _s, _r in items}
    out = {}
    try:
        try:
            acc = _group_dn(c)
        except GroupConfigError as e:
            acc = None
            if time.time() - _cfg_warned.get("acc", 0) > 900:  # at most every 15 minutes into the log
                _cfg_warned["acc"] = time.time()
                pklog.warn("auth", f"Nachprüfung der Sitzungen: {e} – bis das behoben ist, ist niemand Hauptadmin.")
        tenants = []
        for t in db.q("SELECT id, admin_group_dn, admin_group_sid FROM tenants WHERE COALESCE(admin_group, '') != '' "
                      "AND collection_id IS NOT NULL ORDER BY id"):
            gdn = group_dn_by_sid(c, t.get("admin_group_sid")) if t.get("admin_group_sid") else t.get("admin_group_dn")
            if gdn:  # group deleted in the AD (SID unknown) -> this tenant no longer gives anyone access
                tenants.append((int(t["id"]), gdn))
        kcache = {}
        for key, sam, role in items:
            try:
                found = _search(c, config.BASE_DN, f"(&(objectClass=user)(objectCategory=person)"
                                                   f"(sAMAccountName={escape_filter_chars(sam)}))",
                                ["distinguishedName", "memberOf", "userAccountControl", "primaryGroupID", "objectSid"])
                if not found:
                    out[key] = False
                    continue
                e = found[0]
                if int(_attr(e, "userAccountControl", 0) or 0) & 2:
                    out[key] = False
                    continue
                is_acc = bool(acc) and is_member(c, e, acc, strict=True)[0]
                if role == "kiosk":
                    out[key] = bool(is_acc or kiosk_match(c, e, strict=True, cache=kcache))
                    continue
                if is_acc:
                    out[key] = True
                    continue
                tids = [tid for tid, gdn in tenants if is_member(c, e, gdn, strict=True)[0]]
                out[key] = tids if tids else False
            except Exception:
                out[key] = None  # only this session cannot be checked right now
    except Exception:
        for k, _s, _r in items:
            out.setdefault(k, None)
    finally:
        try:
            c.unbind()
        except Exception:
            pass
    for k, _s, _r in items:
        out.setdefault(k, None)
    return out


def still_allowed(sam, role="admin"):
    """Re-check a single session (see check_sessions)."""
    return check_sessions([(0, sam, role)]).get(0)


def _admin_member(c, e):
    """Member of the access group? (Administrators may also use the kiosk for their own computer.)"""
    try:
        return bool(is_member(c, e, _group_dn(c))[0])
    except ADError:
        return False


def sso_user(sam):
    """Windows logon at the kiosk: look up the user from a valid Kerberos ticket with the service account.
    Always yields the role "kiosk" - administration still requires user name and password."""
    sam = str(sam or "").strip()
    if not sam or len(sam) > 256:
        raise ADError("Kein Benutzername im Ticket.")
    try:
        c = service_conn()
    except Exception as e:
        raise ADError(f"AD nicht erreichbar (Dienstkonto): {e}")
    try:
        found = _search(c, config.BASE_DN, f"(&(objectClass=user)(objectCategory=person)(|(sAMAccountName={escape_filter_chars(sam)})"
                        f"(userPrincipalName={escape_filter_chars(sam)}@*)))",
                        ["distinguishedName", "displayName", "sAMAccountName", "memberOf", "userAccountControl",
                         "primaryGroupID", "objectSid"])
        found = [e for e in found if str(_attr(e, "sAMAccountName", "") or "").lower() == sam.lower()]  # only exactly this account
        if not found:
            raise ADError("Benutzerobjekt nicht gefunden (Basis-DN prüfen).")
        e = found[0]
        if int(_attr(e, "userAccountControl", 0) or 0) & 2:
            raise ADError("Ihr Benutzerkonto ist deaktiviert.")
        if kiosk_match(c, e):
            how = "kiosk"
        elif _admin_member(c, e):
            how = "admin"
        else:
            raise ADError("Kein Zugriff: Sie gehören keiner Kiosk-Gruppe oder -OU an.")
        s2 = _attr(e, "sAMAccountName", sam)
        return {"username": s2, "display_name": _attr(e, "displayName", s2) or s2, "dn": e["dn"], "via": how, "role": "kiosk"}
    finally:
        try:
            c.unbind()
        except Exception:
            pass


def _cn(dn):
    m = re.match(r"\s*CN=((?:\\.|[^,])+)", dn or "", re.I)
    return m.group(1).replace("\\", "") if m else dn


def display_name(sam):
    """Display name of a user (for "Angemeldeter Benutzer" (logged-on user))."""
    c = service_conn()
    try:
        res = _search(c, config.BASE_DN, f"(&(objectClass=user)(sAMAccountName={escape_filter_chars(sam)}))",
                      ["displayName"])
        return _attr(res[0], "displayName") if res else None
    finally:
        c.unbind()


# --- LAPS and BitLocker -----------------------------------------------------
LAPS_ATTRS = ["msLAPS-Password", "msLAPS-EncryptedPassword", "msLAPS-PasswordExpirationTime",
              "ms-Mcs-AdmPwd", "ms-Mcs-AdmPwdExpirationTime"]
BL_ATTRS = ["msFVE-RecoveryPassword", "msFVE-RecoveryGuid", "msFVE-VolumeGuid", "whenCreated", "cn"]


def _computer_dn(c, dn, name):
    if dn:
        return dn
    res = _search(c, config.BASE_DN, f"(&(objectClass=computer)(cn={escape_filter_chars(name)}))", ["distinguishedName"])
    if not res:
        raise ADError(f"Computerobjekt {name} wurde im AD nicht gefunden.")
    return res[0]["dn"]


def _read_attrs(c, dn, attrs):
    """Reads attributes one by one - unknown (schema not extended) or locked ones are skipped."""
    out = {}
    for a in attrs:
        try:
            ok = c.search(dn, "(objectClass=*)", "BASE", attributes=[a])
        except Exception:
            continue
        if not ok:
            continue
        for e in c.response or []:
            if e.get("type") == "searchResEntry":
                raw = e.get("raw_attributes", {}).get(a)
                if raw:
                    out[a] = raw[0] if isinstance(raw, list) else raw
    return out


def _txt(v):
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)


def laps(dn, name):
    """LAPS password (Windows LAPS in plain text or legacy LAPS). Encrypted passwords
    (Windows LAPS with encryption) cannot be decrypted outside Windows."""
    c = service_conn()
    try:
        dn = _computer_dn(c, dn, name)
        a = _read_attrs(c, dn, LAPS_ATTRS)
    finally:
        c.unbind()
    res = {"dn": dn, "found": False}
    if "msLAPS-Password" in a:
        try:
            j = json.loads(_txt(a["msLAPS-Password"]))
            res.update({"found": True, "kind": "Windows LAPS", "account": j.get("n"), "password": j.get("p"),
                        "updated": _filetime(int(j.get("t", "0"), 16)) if j.get("t") else None})
        except (ValueError, TypeError):
            res.update({"found": True, "kind": "Windows LAPS", "password": _txt(a["msLAPS-Password"])})
        if "msLAPS-PasswordExpirationTime" in a:
            res["expires"] = _filetime(_txt(a["msLAPS-PasswordExpirationTime"]))
    elif "ms-Mcs-AdmPwd" in a:
        res.update({"found": True, "kind": "LAPS (Legacy)", "account": "Administrator", "password": _txt(a["ms-Mcs-AdmPwd"])})
        if "ms-Mcs-AdmPwdExpirationTime" in a:
            res["expires"] = _filetime(_txt(a["ms-Mcs-AdmPwdExpirationTime"]))
    elif "msLAPS-EncryptedPassword" in a:
        res.update({"found": True, "kind": "Windows LAPS (verschlüsselt)", "encrypted": True,
                    "hint": "Das Kennwort ist im AD verschlüsselt gespeichert und kann nur unter Windows "
                            "(Get-LapsADPassword) entschlüsselt werden. Für POCKET KNIFE die LAPS-Verschlüsselung "
                            "für diese OU deaktivieren oder das Kennwort direkt in AD-Benutzer und -Computer ansehen."})
        if "msLAPS-PasswordExpirationTime" in a:
            res["expires"] = _filetime(_txt(a["msLAPS-PasswordExpirationTime"]))
    if not res["found"]:
        res["hint"] = ("Kein LAPS-Kennwort lesbar: LAPS ist für diesen Computer nicht aktiv, oder das Dienstkonto hat "
                       "kein Leserecht (Windows LAPS: Set-LapsADReadPasswordPermission; Legacy: "
                       "Set-AdmPwdReadPasswordPermission auf die OU).")
    return res


def bitlocker_keys(dn, name):
    """BitLocker recovery key from the msFVE-RecoveryInformation objects under the computer."""
    c = service_conn()
    try:
        dn = _computer_dn(c, dn, name)
        try:
            entries = [e for e in c.extend.standard.paged_search(dn, "(objectClass=msFVE-RecoveryInformation)", "LEVEL",
                                                                 attributes=BL_ATTRS, paged_size=100, generator=True)
                       if e.get("type") == "searchResEntry"]
        except Exception:
            entries = []
    finally:
        c.unbind()
    keys = []
    for e in entries:
        raw = e.get("raw_attributes", {})
        pw = raw.get("msFVE-RecoveryPassword")
        guid = raw.get("msFVE-RecoveryGuid")
        cn = _txt((raw.get("cn") or [b""])[0])
        wc = (raw.get("whenCreated") or [None])[0]
        created = cn.split("{")[0] if "{" in cn else (_gentime(_txt(wc)) if wc else "")
        kid = ""
        if guid:
            g = guid[0]
            kid = "{" + str(uuid.UUID(bytes_le=bytes(g))).upper() + "}" if len(g) == 16 else _txt(g)
        keys.append({"id": kid, "password": _txt(pw[0]) if pw else None, "created": created.replace("T", " ")[:19]})
    keys.sort(key=lambda k: k["created"] or "", reverse=True)
    res = {"dn": dn, "keys": keys}
    if not keys:
        res["hint"] = ("Keine BitLocker-Schlüssel im AD lesbar: Die Sicherung ins AD ist nicht aktiviert, oder das "
                       "Dienstkonto darf msFVE-RecoveryInformation nicht lesen (Recht „Vollzugriff“ bzw. "
                       "„Lesen“ auf msFVE-RecoveryInformation-Objekte delegieren).")
    elif any(k["password"] is None for k in keys):
        res["hint"] = "Einträge vorhanden, aber das Dienstkonto darf das Attribut msFVE-RecoveryPassword nicht lesen."
    return res


# Windows computers only (other operating systems are not supported)
WINDOWS_FILTER = "(&(objectClass=computer)(operatingSystem=Windows*))"


# --- Computer sync ---------------------------------------------------------
COMPUTER_ATTRS = ["cn", "dNSHostName", "operatingSystem", "operatingSystemVersion", "distinguishedName",
                  "lastLogonTimestamp", "whenCreated", "userAccountControl", "description", "objectGUID", "location",
                  "memberOf"]


def _guid(e):
    raw_guid = _raw(e, "objectGUID")
    if not raw_guid:
        return None
    return str(uuid.UUID(bytes_le=bytes(raw_guid))) if len(raw_guid) == 16 else str(_attr(e, "objectGUID"))


def _upsert(e, now, current=None):
    """Adopt a computer object from the AD. Returns (computer_id, new?). current: GUIDs of all computer objects of this
    sync - an entry of the same name whose GUID is no longer among them is the same computer after a domain rejoin."""
    guid = _guid(e)
    name = _attr(e, "cn") or ""
    dns = _attr(e, "dNSHostName") or (f"{name}.{config.DOMAIN}" if config.DOMAIN else name)
    uac = int(_attr(e, "userAccountControl", 0) or 0)
    row = (name, dns, e["dn"], _attr(e, "description"), _attr(e, "operatingSystem"),
           _attr(e, "operatingSystemVersion"), 0 if uac & 2 else 1,
           _filetime(_raw(e, "lastLogonTimestamp")), _gentime(_raw(e, "whenCreated")))
    ex = db.q1("SELECT id FROM computers WHERE ad_guid=?", (guid,))
    if not ex:
        ex = db.q1("SELECT id FROM computers WHERE (ad_guid IS NULL OR ad_guid='') AND lower(name)=lower(?)", (name,))
        if ex:
            db.ex("UPDATE computers SET ad_guid=? WHERE id=?", (guid, ex["id"]))
    if not ex and current is not None and name:
        # Audit 2026-11: domain rejoin (computer object deleted and created again, new GUID) - the computer keeps its
        # entry (inventory, history, collections) instead of appearing twice. Only if the old object is really gone:
        # its GUID is not among the objects of this sync (in a domain the computer name is unique)
        old = [r for r in db.q("SELECT id, ad_guid FROM computers WHERE lower(name)=lower(?) AND COALESCE(ad_guid, '') != ''",
                               (name,)) if r["ad_guid"] not in current]
        if len(old) == 1:
            ex = old[0]
            db.ex("UPDATE computers SET ad_guid=?, ad_missing_since=NULL WHERE id=?", (guid, ex["id"]))
            pklog.info("ad", f"AD-Abgleich: {name} wurde neu in die Domäne aufgenommen (neues Computerobjekt) – "
                             "der bisherige Eintrag wird weiterverwendet.", computer_id=ex["id"])
    new = False
    if ex:
        db.ex("""UPDATE computers SET name=?, dns_name=?, dn=?, description=?, ad_os=?, ad_os_version=?,
                 ad_enabled=?, ad_last_logon=?, ad_created=?, ad_present=1 WHERE id=?""", row + (ex["id"],))
        cid = ex["id"]
    else:
        cid = db.ex("""INSERT INTO computers(name, dns_name, dn, description, ad_os, ad_os_version, ad_enabled,
                 ad_last_logon, ad_created, ad_guid, ad_present, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,1,?)""",
                    row + (guid, now))
        new = True
    mo = e["attributes"].get("memberOf") or []
    mo = mo if isinstance(mo, list) else [mo]
    groups = [{"name": _cn(g), "dn": g} for g in mo]
    db.ex("UPDATE computers SET ad_location=? WHERE id=?", (_attr(e, "location"), cid))
    db.ex("INSERT INTO inventory_data(computer_id, category, json, updated) VALUES(?,?,?,?) "
          "ON CONFLICT(computer_id, category) DO UPDATE SET json=excluded.json, updated=excluded.updated",
          (cid, "ad_groups", json.dumps(sorted(groups, key=lambda x: x["name"].lower()), ensure_ascii=False), now))
    return cid, new


def refresh_computer(cid):
    """Scanner "Active Directory": re-read the AD data of a single computer."""
    comp = db.q1("SELECT name, dn, ad_guid FROM computers WHERE id=?", (cid,))
    if not comp:
        return False
    c = service_conn()
    try:
        flt = f"(&(objectClass=computer)(cn={escape_filter_chars(comp['name'])}))"
        res = _search(c, config.BASE_DN, flt, COMPUTER_ATTRS)
    finally:
        c.unbind()
    if comp.get("ad_guid"):
        res = [e for e in res if _guid(e) == comp["ad_guid"]] or res
    if not res:
        db.ex("UPDATE computers SET ad_present=0 WHERE id=?", (cid,))
        return False
    with db.tx():
        _upsert(res[0], util.now())
    return True


# --- Include/exclude containers (OUs) --------------------------------------------------
def split_dn(dn):
    """Split a DN into RDNs (respects escaped commas "\\,")."""
    parts, cur, esc = [], "", False
    for ch in dn or "":
        if esc:
            cur += ch
            esc = False
        elif ch == "\\":
            cur += ch
            esc = True
        elif ch == ",":
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur.strip())
    return parts


def parent_dn(dn):
    p = split_dn(dn)
    return ",".join(p[1:]) if len(p) > 1 else ""


def rdn_name(dn):
    p = split_dn(dn)
    if not p:
        return dn
    v = p[0].split("=", 1)[-1]
    return re.sub(r"\\(.)", r"\1", v)


def dn_path(dn):
    """'OU=MOBILE,OU=WORKSTATION,DC=firma,DC=local' -> 'firma.local/WORKSTATION/MOBILE'"""
    parts = split_dn(dn)
    dcs = [p.split("=", 1)[1] for p in parts if p.upper().startswith("DC=")]
    rest = [re.sub(r"\\(.)", r"\1", p.split("=", 1)[1]) for p in parts if not p.upper().startswith("DC=")]
    return "/".join([".".join(dcs)] + list(reversed(rest)))


def _is_under(dn, base):
    a, b = norm_dn(dn), norm_dn(base)
    return a == b or a.endswith("," + b)


def container_rules():
    """[{dn, include}] - default: include the base(s) from the .env."""
    raw = db.setting("ad_containers")
    try:
        rules = json.loads(raw) if raw else None
    except ValueError:
        rules = None
    if not rules:
        rules = [{"dn": b, "include": True} for b in config.COMPUTER_BASE_DNS]
    return [{"dn": r["dn"], "include": bool(r.get("include", True))} for r in rules if r.get("dn")]


def rule_for(dn, rules):
    """The nearest rule (longest matching container) decides."""
    best = None
    for r in rules:
        if _is_under(dn, r["dn"]) and (best is None or len(norm_dn(r["dn"])) > len(norm_dn(best["dn"]))):
            best = r
    return best


def list_containers():
    """All OUs and containers of the domain (for the selection in the settings)."""
    c = service_conn()
    try:
        res = _search(c, config.BASE_DN, "(|(objectClass=organizationalUnit)(&(objectClass=container)(!(isCriticalSystemObject=FALSE))))",
                      ["distinguishedName", "description"])
        res = [e for e in res if not re.match(r"(?i)^CN=(System|Program Data|ForeignSecurityPrincipals|Managed Service Accounts|"
                                               r"Keys|LostAndFound|NTDS Quotas|TPM Devices|Infrastructure|Builtin|Users)(,|$)", e["dn"])
               or e["dn"].upper().startswith("CN=COMPUTERS,")]
    finally:
        c.unbind()
    counts = {}
    for r in db.q("SELECT dn FROM computers WHERE dn IS NOT NULL AND ad_present=1"):
        p = parent_dn(r["dn"])
        while p:
            counts[norm_dn(p)] = counts.get(norm_dn(p), 0) + 1
            if norm_dn(p) == norm_dn(config.BASE_DN):
                break
            p = parent_dn(p)
    out = [{"dn": config.BASE_DN, "path": dn_path(config.BASE_DN), "count": counts.get(norm_dn(config.BASE_DN), 0)}]
    for e in res:
        out.append({"dn": e["dn"], "path": dn_path(e["dn"]), "count": counts.get(norm_dn(e["dn"]), 0)})
    out.sort(key=lambda x: x["path"].lower())
    return out


# --- Browse the AD (tree selection for OUs and groups) ----------------------------------------
_HIDDEN = re.compile(r"(?i)^CN=(System|Program Data|ForeignSecurityPrincipals|Managed Service Accounts|Keys|LostAndFound|"
                     r"NTDS Quotas|TPM Devices|Infrastructure)(,|$)")
_GROUP_TYPE = {2: "global", 4: "lokal (Domäne)", 8: "universell"}


def _under_base(dn):
    b = norm_dn(config.BASE_DN)
    d = norm_dn(dn)
    return d == b or d.endswith("," + b)


def _oc_list(e):
    """objectClass as a list of lowercase names - ldap3 returns lists without a schema fetch (get_info=NONE)."""
    v = (e.get("attributes") or {}).get("objectClass") or []
    if not isinstance(v, (list, tuple)):
        v = [v]
    return [str(x).lower() for x in v]


def _browse_item(e):
    oc = _oc_list(e)
    name = str(_attr(e, "name") or rdn_name(e["dn"]))
    desc = str(_attr(e, "description") or "")[:200]
    if "group" in oc:
        try:
            gt = int(_attr(e, "groupType") or 0)
        except (TypeError, ValueError):
            gt = 0
        return {"dn": e["dn"], "name": name, "kind": "group", "sam": str(_attr(e, "sAMAccountName") or name),
                "desc": desc, "scope": _GROUP_TYPE.get(gt & 0xE, ""), "security": bool(gt & 0x80000000)}
    return {"dn": e["dn"], "name": name, "kind": "ou" if "organizationalunit" in oc else "container", "desc": desc}


def browse(dn=None, groups=False):
    """One level of the AD: OUs/containers (expandable) and - with groups=True - the groups in them."""
    base = dn or config.BASE_DN
    if not _under_base(base):
        raise ADError("Nur Einträge innerhalb der eigenen Domäne.")
    flt = "(|(objectClass=organizationalUnit)(objectClass=container)(objectClass=builtinDomain)" + \
          ("(objectClass=group)" if groups else "") + ")"
    c = service_conn()
    try:
        c.search(base, flt, LEVEL, attributes=["objectClass", "name", "description", "sAMAccountName", "groupType"],
                 paged_size=1000)
        rows = [e for e in (c.response or []) if e.get("type") == "searchResEntry"]
    finally:
        c.unbind()
    out = []
    for e in rows:
        if _HIDDEN.match(e["dn"]) or (not groups and e["dn"].upper().startswith("CN=BUILTIN,")):
            continue
        out.append(_browse_item(e))
    out.sort(key=lambda x: (x["kind"] == "group", x["name"].lower()))
    return {"dn": base, "path": dn_path(base), "items": out}


def search_groups(q, limit=50):
    q = (q or "").strip()
    if len(q) < 2:
        return []
    esc = escape_filter_chars(q)
    c = service_conn()
    try:
        c.search(config.BASE_DN, f"(&(objectClass=group)(|(cn=*{esc}*)(sAMAccountName=*{esc}*)(description=*{esc}*)))", SUBTREE,
                 attributes=["objectClass", "name", "sAMAccountName", "description", "groupType"], size_limit=limit)
        rows = [e for e in (c.response or []) if e.get("type") == "searchResEntry"]
    finally:
        c.unbind()
    out = []
    for e in rows:
        it = _browse_item(e)
        it["kind"] = "group"
        it["path"] = dn_path(parent_dn(e["dn"]) or e["dn"])
        out.append(it)
    return sorted(out, key=lambda x: x["name"].lower())


AD_DELETE_GRACE_DAYS = 7  # "delete from POCKET KNIFE": only after this many days of continuous absence


def sync_computers(user=None):
    flt = WINDOWS_FILTER  # fixed: Windows computers only
    attrs = COMPUTER_ATTRS
    rules = container_rules()
    bases = [r["dn"] for r in rules if r["include"]]
    # Do not search bases twice that lie below another included base
    bases = [b for b in bases if not any(o != b and _is_under(b, o) for o in bases)]
    sync_disabled = bool(db.setting("ad_sync_disabled"))
    if not bases:
        # Without an included container, "nothing found" would count as "all disappeared"
        db.set_setting("ad_last_sync", util.now())
        db.set_setting("ad_last_status", "Fehler: kein Container eingeschlossen (Einstellungen → Active Directory)")
        raise ADError("Kein AD-Container eingeschlossen – Abgleich übersprungen (Einstellungen → Active Directory).")
    try:
        c = service_conn()
    except ADError as e:
        db.set_setting("ad_last_sync", util.now())
        db.set_setting("ad_last_status", f"Fehler: {e}")
        raise
    found = []
    try:
        for base in bases:
            found.extend(_search(c, base, flt, attrs))
        objects = _container_objects(c)
    except Exception as e:
        db.set_setting("ad_last_sync", util.now())
        db.set_setting("ad_last_status", f"Fehler: {e}")
        raise
    finally:
        c.unbind()
    keep = []
    disabled = {}  # GUID -> DN; disabled and not synced - but still in the AD, so not "disappeared"
    for e in found:
        dn = e["dn"]
        r = rule_for(dn, rules)
        if not r or not r["include"]:
            continue
        if not sync_disabled and int(_attr(e, "userAccountControl", 0) or 0) & 2:
            g = _guid(e)
            if g:
                disabled[g] = dn
            continue
        keep.append(e)
    seen, added, updated, new_ids = set(), 0, 0, []
    now = util.now()
    current = {g for g in (_guid(e) for e in found) if g}
    with db.tx():
        for e in keep:
            guid = _guid(e)
            if not guid or guid in seen:
                continue
            seen.add(guid)
            cid, new = _upsert(e, now, current)
            if new:
                added += 1
                new_ids.append(cid)
            else:
                updated += 1
        known = db.q("SELECT id, ad_guid, COALESCE(ad_present, 1) present, ad_missing_since FROM computers "
                     "WHERE ad_guid IS NOT NULL AND ad_guid != ''")
        dis_ids = [r["id"] for r in known if r["ad_guid"] in disabled]
        if dis_ids:
            ph = ",".join("?" * len(dis_ids))
            db.ex(f"UPDATE computers SET ad_enabled=0, ad_present=1, ad_missing_since=NULL WHERE id IN ({ph})", dis_ids)
            for r in known:  # 2.69.1: where they are now - otherwise their old OU would stay in the tree after a move
                if r["ad_guid"] in disabled:
                    db.ex("UPDATE computers SET dn=? WHERE id=?", (disabled[r["ad_guid"]], r["id"]))
        db.ex("UPDATE computers SET ad_missing_since=NULL WHERE ad_present=1 AND ad_missing_since IS NOT NULL")
        present = [r for r in known if r["present"]]
        # Count only those previously present - ones already marked missing would otherwise trigger the protection permanently
        missing = [r["id"] for r in present if r["ad_guid"] not in seen and r["ad_guid"] not in disabled]
        # Protection: if a large part (or everything) suddenly disappears, the search/container is more likely wrong than the inventory
        if missing and ((len(present) >= 10 and len(missing) > max(5, len(present) * 0.25))
                        or (len(present) >= 3 and len(missing) == len(present))):
            pklog.warn("ad", f"AD-Abgleich: {len(missing)} von {len(present)} Computern wären nicht mehr im Abgleich – "
                             f"zur Sicherheit nicht als fehlend markiert/gelöscht. Container-Einstellungen prüfen.", user=user)
            missing = []
        if missing:
            ph = ",".join("?" * len(missing))
            db.ex(f"UPDATE computers SET ad_present=0, ad_missing_since=? WHERE id IN ({ph})", [now] + missing)
        # Older "nicht im AD" (not in the AD) entries (from before this version) start their grace period now.
        # Audit 2026-11: only computers that came from the AD - manually added ones (no ad_guid) were deleted after the grace period
        db.ex("UPDATE computers SET ad_missing_since=? WHERE ad_present=0 AND ad_missing_since IS NULL "
              "AND COALESCE(ad_guid, '') != ''", (now,))
        db.ex("UPDATE computers SET ad_missing_since=NULL WHERE COALESCE(ad_guid, '') = '' AND ad_missing_since IS NOT NULL")
        removed = 0
        if db.setting("ad_remove_missing"):
            # Delete only after a grace period: a computer must be missing for AD_DELETE_GRACE_DAYS continuously
            # (protects against missing read rights on an OU, brief LDAP problems, etc.)
            gone = [r["id"] for r in db.q("SELECT id FROM computers WHERE ad_present=0 AND ad_missing_since IS NOT NULL "
                                          "AND COALESCE(ad_guid, '') != '' AND ad_missing_since < ?",
                                          (util.ago(days=AD_DELETE_GRACE_DAYS),))]
            if gone:
                db.ex(f"DELETE FROM computers WHERE id IN ({','.join('?' * len(gone))})", gone)
                removed = len(gone)
    try:
        sync_ad_collections(objects)
    except Exception as e:  # collections must not make the sync fail
        pklog.warn("ad", f"AD-Sammlungen konnten nicht aktualisiert werden: {e}")
    if new_ids:
        # New computers: scan with the default profile as soon as they are online
        from . import profiles
        try:
            profiles.mark_new(new_ids)
        except Exception:
            pass
    status = (f"Erfolgreich: {len(seen)} Computer ({added} neu, {updated} aktualisiert, "
              f"{len(missing)} nicht mehr im Abgleich" + (f", {removed} nach {AD_DELETE_GRACE_DAYS} Tagen gelöscht" if removed else "") + ")")
    if removed:
        pklog.info("ad", f"AD-Abgleich: {removed} Computer gelöscht (seit über {AD_DELETE_GRACE_DAYS} Tagen nicht mehr im AD).", user=user)
    db.set_setting("ad_last_sync", now)
    db.set_setting("ad_last_status", status)
    pklog.info("ad", f"AD-Abgleich: {len(found)} Computer gefunden, {added} neu, {updated} aktualisiert, "
                     f"{len(missing)} nicht mehr im Abgleich.", user=user)
    return {"found": len(seen), "added": added, "updated": updated, "missing": len(missing)}


def _container_objects(c):
    """2.69.1: all OUs, containers and groups of the domain: {comparable DN: (DN, objectGUID)}. With it the collections follow
    an OU or group that was moved or renamed. None if it cannot be read - then nothing counts as gone."""
    try:
        rows = _search(c, config.BASE_DN, "(|(objectClass=organizationalUnit)(objectClass=container)(objectClass=group))",
                       ["objectGUID"])
    except Exception as e:  # must not make the computer sync fail
        pklog.warn("ad", f"OUs und Gruppen konnten nicht gelesen werden – verschobene OUs werden diesmal nicht erkannt: {e}")
        return None
    return {norm_dn(x["dn"]): (x["dn"], _guid(x)) for x in rows if x.get("dn")} or None


def _referenced_collections():
    ids = set()
    for table, col in (("schedules", "targets"), ("scan_profiles", "collections")):
        for r in db.q(f"SELECT {col} AS v FROM {table}"):
            try:
                v = json.loads(r["v"] or "null")
            except ValueError:
                continue
            if isinstance(v, dict):
                v = v.get("collections") or []
            ids.update(int(x) for x in (v or []) if str(x).lstrip("-").isdigit())
    try:
        from . import access
        for r in db.q("SELECT collection_id, collection_ids FROM tenants"):
            ids.update(access.tenant_cols(r))
    except Exception:
        pass
    try:
        from . import collections_
        ids.update(collections_.referenced_ids())
    except Exception:
        pass
    # 2.69.1: own collections below an OU contain only its computers - without the parent they would suddenly contain more
    ids.update(r["parent_id"] for r in db.q("SELECT DISTINCT parent_id FROM collections WHERE builtin=0 AND parent_id IS NOT NULL"))
    return ids


# --- Automatic collections from OUs and AD groups ------------------------------------------
AD_BUILTIN = 2  # builtin=2: maintained by POCKET KNIFE from the AD (not editable, but copyable)


def _ad_coll(kind, dn, name, parent, ctype, flt, sort):
    row = db.q1("SELECT id FROM collections WHERE ad_kind=? AND lower(ad_dn)=lower(?)", (kind, dn))
    fj = json.dumps(flt, ensure_ascii=False)
    if row:
        db.ex("UPDATE collections SET name=?, parent_id=?, type=?, match='all', filters=?, builtin=?, sort=?, ad_gone=NULL WHERE id=?",
              (name, parent, ctype, fj, AD_BUILTIN, sort, row["id"]))
        return row["id"]
    return db.ex("INSERT INTO collections(name, parent_id, type, match, filters, builtin, sort, ad_dn, ad_kind) "
                 "VALUES(?,?,?,'all',?,?,?,?,?)", (name, parent, ctype, fj, AD_BUILTIN, sort, dn, kind))


def _ends(dn):
    return {"type": "group", "match": "any", "items": [
        {"type": "cond", "table": "computer", "column": "ou", "op": "ends", "value": "," + dn}]}


def _follow_moves(objects, lost=None):
    """2.69.1: an OU or group moved or renamed in the AD keeps its collection (recognised by the objectGUID) - schedules,
    scan profiles, tenants and overview tiles that use it continue to apply to the same computers. lost: see _lost_moves."""
    from . import collections_
    by_guid = {g: dn for dn, g in objects.values() if g}
    rows = db.q("SELECT id, name, ad_dn, ad_guid, ad_kind FROM collections WHERE builtin=? AND ad_kind IN ('ou', 'group')", (AD_BUILTIN,))
    for r in rows:
        dn = by_guid.get(r["ad_guid"]) if r["ad_guid"] else (lost or {}).get(r["id"])
        if dn and norm_dn(dn) != norm_dn(r["ad_dn"]):
            pklog.info("ad", f"AD-Abgleich: {dn_path(r['ad_dn'])} liegt jetzt unter {dn_path(dn)} – die Sammlung zieht mit um.")
            if r["id"] in (lost or {}):  # says why the old one had stayed in the tree
                users = ", ".join(collections_.used_by([r["id"]]))
                pklog.info("ad", f"{dn_path(r['ad_dn'])} stand noch im Baum, weil sie hier verwendet wird: {users}")
            r["moved"] = True
            r["ad_dn"] = dn
            db.ex("UPDATE collections SET ad_dn=? WHERE id=?", (dn, r["id"]))
    for r in rows:  # not known yet, or deleted and created again under the same name at the same place
        if not r.get("moved") and norm_dn(r["ad_dn"]) in objects:
            guid = objects[norm_dn(r["ad_dn"])][1]
            if guid and guid != r["ad_guid"]:
                r["ad_guid"] = guid
                db.ex("UPDATE collections SET ad_guid=? WHERE id=?", (guid, r["id"]))
    first: dict = {}
    for r in sorted(rows, key=lambda x: (not x.get("moved"), x["id"])):  # two for the same OU: the older one that moved stays
        k = (r["ad_kind"], norm_dn(r["ad_dn"]))
        if k in first:
            collections_.replace_refs(r["id"], first[k])
            db.ex("UPDATE collections SET parent_id=? WHERE parent_id=?", (first[k], r["id"]))
            db.ex("DELETE FROM collections WHERE id=?", (r["id"],))
        else:
            first[k] = r["id"]


def _lost_moves(objects):
    """2.69.1: OUs/groups moved before their objectGUID was known: {collection ID: new DN}. Looked up once, when such a used
    collection is first found to be gone. OUs: the daily backups still know which computers were in the old OU - where
    (more than half of) them are now, below an OU of the same name, is the moved OU. Nothing is guessed by name alone.
    Groups: their name is unique in the domain."""
    from . import backup
    used = _referenced_collections()
    lost = [r for r in db.q("SELECT id, ad_dn, ad_kind FROM collections WHERE builtin=? AND ad_kind IN ('ou', 'group') "
                            "AND ad_guid IS NULL AND COALESCE(ad_gone, 0)=0", (AD_BUILTIN,))
            if r["id"] in used and norm_dn(r["ad_dn"]) not in objects]
    out = {}
    for r in [x for x in lost if x["ad_kind"] == "group"]:
        hits = [dn for k, (dn, _g) in objects.items() if split_dn(k)[0] == split_dn(norm_dn(r["ad_dn"]))[0]]
        if len(hits) == 1:
            out[r["id"]] = hits[0]
    open_ = [x for x in lost if x["ad_kind"] == "ou"]
    now = {r["ad_guid"]: r["dn"] for r in db.q("SELECT ad_guid, dn FROM computers WHERE COALESCE(ad_guid, '') != '' AND ad_present=1 "
                                               "AND COALESCE(dn, '') != ''")} if open_ else {}
    for b in backup.listing() if open_ else []:
        if not open_:
            break
        try:
            before = backup.computer_dns(b["name"])
        except Exception as e:  # noqa: BLE001 - a damaged backup: the next one may do
            pklog.warn("ad", f"Sicherung {b['name']} konnte nicht gelesen werden: {e}")
            continue
        for r in list(open_):
            n = len(split_dn(r["ad_dn"]))
            votes: dict = {}
            total = 0
            for guid, dn in before:
                if not _is_under(dn, r["ad_dn"]):
                    continue
                total += 1
                new = split_dn(now.get(guid) or "")
                tail = len(split_dn(dn)) - n  # computer and OUs in between, unchanged by the move
                if norm_dn(",".join(new[:tail])) == norm_dn(",".join(split_dn(dn)[:tail])):
                    votes[norm_dn(",".join(new[tail:]))] = votes.get(norm_dn(",".join(new[tail:])), 0) + 1
            if not total:
                continue  # backup from after the move - an older one knows it
            open_.remove(r)
            top = max(votes, key=lambda k: votes[k], default="")
            if top in objects and votes[top] * 2 > total and split_dn(top)[0] == split_dn(norm_dn(r["ad_dn"]))[0]:
                out[r["id"]] = objects[top][0]
    return out


def sync_ad_collections(objects=None):
    """Mirrors the OU structure (only containers with computers) and the computer groups as collections.
    objects: see _container_objects (None = unknown, e.g. when only the setting was changed: nothing moves or counts as gone)."""
    from . import access, collections_
    want_ou = bool(db.setting("ad_ou_collections"))
    want_grp = bool(db.setting("ad_group_collections"))
    keep = set()
    lost = _lost_moves(objects) if objects else {}  # reads backups - not inside the transaction
    with db.tx():
        if objects:
            _follow_moves(objects, lost)
        # Used by schedules, scan profiles, tenants ...: kept even if the OU/group has no computers at the moment
        used = _referenced_collections()
        still: dict = {k: {} for k in ("ou", "group")}  # used and still in the AD: name and place are kept up to date as well
        if objects:
            for r in db.q("SELECT id, ad_dn, ad_kind FROM collections WHERE builtin=? AND ad_kind IN ('ou', 'group')", (AD_BUILTIN,)):
                if r["id"] in used and norm_dn(r["ad_dn"]) in objects:
                    still[r["ad_kind"]][norm_dn(r["ad_dn"])] = objects[norm_dn(r["ad_dn"])][0]
        present: set = set()  # DNs seen with computers - certainly exist
        root = None
        if want_ou or want_grp:
            root = _ad_coll("root", config.BASE_DN, config.DOMAIN or dn_path(config.BASE_DN), None, "dynamic",
                            _ends(config.BASE_DN), -10)
            keep.add(root)
        if want_ou:
            base = norm_dn(config.BASE_DN)
            containers: dict = {}
            for p in [parent_dn(r["dn"]) for r in db.q("SELECT dn FROM computers WHERE dn IS NOT NULL AND dn != '' AND ad_present=1")] \
                    + list(still["ou"].values()):
                while p and norm_dn(p) != base and _is_under(p, config.BASE_DN):
                    containers.setdefault(norm_dn(p), p)
                    p = parent_dn(p)
            present.update(containers)
            ids = {base: root}
            for dn in sorted(containers.values(), key=lambda d: len(split_dn(d))):
                par = ids.get(norm_dn(parent_dn(dn)), root)
                ids[norm_dn(dn)] = _ad_coll("ou", dn, rdn_name(dn), par, "dynamic", _ends(dn), 0)
                keep.add(ids[norm_dn(dn)])
        if want_grp:
            groups = {}
            for r in db.q("SELECT json FROM inventory_data WHERE category='ad_groups'"):
                try:
                    for g in json.loads(r["json"] or "[]"):
                        if g.get("dn"):
                            groups[norm_dn(g["dn"])] = g
                except ValueError:
                    continue
            for k, dn in still["group"].items():
                groups.setdefault(k, {"name": rdn_name(dn), "dn": dn})
            present.update(groups)
            if groups:
                folder = _ad_coll("groups", "groups:" + config.BASE_DN, "Gruppen", root, "folder",
                                  {"type": "group", "match": "all", "items": []}, 99)
                keep.add(folder)
                for g in sorted(groups.values(), key=lambda x: x["name"].lower()):
                    flt = {"type": "group", "match": "all", "items": [
                        {"type": "cond", "table": "ad_groups", "column": "dn", "op": "equals", "value": g["dn"]}]}
                    keep.add(_ad_coll("group", g["dn"], g["name"], folder, "dynamic", flt, 0))
        # 2.69.1: the tree shows exactly what is in the AD. Used, but the OU/group no longer exists there: not shown anywhere any
        # more; only the entry stays, so that a schedule does not lose its target silently - it carries the yellow "!" instead
        if objects:
            for r in db.q("SELECT id, name, ad_dn, ad_gone FROM collections WHERE builtin=? AND ad_kind IN ('ou', 'group')", (AD_BUILTIN,)):
                if r["id"] in used and r["id"] not in keep and norm_dn(r["ad_dn"]) not in objects and norm_dn(r["ad_dn"]) not in present:
                    keep.add(r["id"])
                    if not r["ad_gone"]:
                        db.ex("UPDATE collections SET ad_gone=1, parent_id=NULL WHERE id=?", (r["id"],))
                        users = ", ".join(collections_.used_by([r["id"]]))
                        pklog.warn("ad", f"{dn_path(r['ad_dn'])} gibt es im Active Directory nicht mehr, wird aber noch verwendet: {users}")
        # The rest of the used ones (e.g. structure switched off, objects unknown) stays where it is
        allc = {r["id"]: r["parent_id"] for r in db.q("SELECT id, parent_id FROM collections")}
        for cid in list(used):
            p = cid
            while p in allc and p not in keep:
                if db.val("SELECT builtin FROM collections WHERE id=?", (p,)) == AD_BUILTIN:
                    keep.add(p)
                p = allc.get(p)
        old = [r["id"] for r in db.q("SELECT id FROM collections WHERE builtin=? AND ad_kind IS NOT NULL", (AD_BUILTIN,))
               if r["id"] not in keep]
        for oid in old:
            db.ex("UPDATE collections SET parent_id=NULL WHERE parent_id=? AND builtin != ?", (oid, AD_BUILTIN))
            db.ex("DELETE FROM collections WHERE id=?", (oid,))
        if objects:  # new ones get their objectGUID right away, so that the very next move is recognised
            for r in db.q("SELECT id, ad_dn FROM collections WHERE builtin=? AND ad_kind IN ('ou', 'group') AND ad_guid IS NULL", (AD_BUILTIN,)):
                if norm_dn(r["ad_dn"]) in objects:
                    db.ex("UPDATE collections SET ad_guid=? WHERE id=?", (objects[norm_dn(r["ad_dn"])][1], r["id"]))
    collections_.invalidate()
    access.flush()
    return len(keep)
