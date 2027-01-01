"""2.69.0: the overview as the user wants it - hide and sort tiles and areas, own tiles for collections.

Stored per user in user_prefs (key "dashboard_layout") as {"tiles": [...], "cards": [...], "hidden": [...]}: the order of the
tiles ("c:<id>" = tile of a collection) and of the areas below, plus the hidden ones. Nothing stored = standard view;
"Standard wiederherstellen" simply deletes the entry. Tiles that come with a later version are not in a stored
layout - they appear at their standard place instead of staying invisible. Deleted collections disappear by
themselves, OU admins only get collections and numbers of their area. The warning of the mass protection is not part
of the layout and cannot be hidden.
"""
import json

from . import access, collections_, db, util

KEY = "dashboard_layout"
TILES = ("computers", "online", "scan_failed", "never_scanned", "outdated_computers", "pending_reboot", "deploy_running",
         "deploy_failed_7d", "packages_broken", "inuse_long", "marks")
CARDS = ("os", "top_outdated", "deployments", "logs", "winget")
MAX_COLLECTIONS = 24


def _cid(key):
    """Collection ID of a tile key "c:<id>", otherwise None."""
    k = str(key)
    return int(k[2:]) if k.startswith("c:") and k[2:].isascii() and k[2:].isdigit() and len(k) < 14 else None


def _merge(order, standard):
    """Stored order; what is missing in it goes to its standard place (behind its predecessor)."""
    out = list(order)
    for i, k in enumerate(standard):
        if k not in out:
            prev = next((p for p in reversed(standard[:i]) if p in out), None)
            out.insert(out.index(prev) + 1 if prev else 0, k)
    return out


def clean(data):
    """Only known keys, each once. Raises ValueError for anything that is not a layout."""
    if not isinstance(data, dict) or not all(isinstance(data.get(k) or [], list) for k in ("tiles", "cards", "hidden")):
        raise ValueError("Ungültige Angaben")
    tiles = [str(k) for k in dict.fromkeys(str(x) for x in data.get("tiles") or []) if k in TILES or _cid(k)]
    if sum(1 for k in tiles if _cid(k)) > MAX_COLLECTIONS:
        raise ValueError(f"Höchstens {MAX_COLLECTIONS} eigene Kacheln")
    cards = [k for k in dict.fromkeys(str(x) for x in data.get("cards") or []) if k in CARDS]
    tiles, cards = _merge(tiles, TILES), _merge(cards, CARDS)
    hid = {str(x) for x in data.get("hidden") or []}
    return {"tiles": tiles, "cards": cards, "hidden": [k for k in tiles + cards if k in hid]}


def is_standard(lay):
    return lay["tiles"] == list(TILES) and lay["cards"] == list(CARDS) and not lay["hidden"]


def _usable(ids, visible):
    """The collections among ids that exist, are no folder and are visible to the user (visible: None = all)."""
    if not ids:
        return {}
    rows = db.q(f"SELECT id, name, builtin, parent_id FROM collections WHERE type != 'folder' AND COALESCE(ad_gone, 0)=0 AND id IN ({','.join('?' * len(ids))})",
                tuple(ids))
    return {r["id"]: r for r in rows if visible is None or r["id"] in visible}


def load(user):
    """Effective layout of the user - a broken entry counts as standard."""
    try:
        lay = clean(json.loads(db.val("SELECT value FROM user_prefs WHERE username=? AND key=?", (user["username"], KEY)) or "{}"))
    except ValueError:
        lay = clean({})
    return lay


def save(user, data, visible=None):
    lay = clean(data)
    ok = _usable([c for c in map(_cid, lay["tiles"]) if c], visible)
    lay["tiles"] = [k for k in lay["tiles"] if not _cid(k) or _cid(k) in ok]
    lay["hidden"] = [k for k in lay["hidden"] if k in lay["tiles"] or k in lay["cards"]]
    if is_standard(lay):
        reset(user)
    else:
        db.ex("INSERT INTO user_prefs(username, key, value, at) VALUES(?,?,?,?) "
              "ON CONFLICT(username, key) DO UPDATE SET value=excluded.value, at=excluded.at",
              (user["username"], KEY, json.dumps(lay), util.now()))
    return lay


def reset(user):
    """Back to the standard view."""
    db.ex("DELETE FROM user_prefs WHERE username=? AND key=?", (user["username"], KEY))


def view(user, visible=None):
    """For the overview: {"tiles", "cards", "hidden", "standard", "collections": {"c:<id>": {name, count, offline, outdated}}}.
    visible: set of collection IDs the user may see (None = all) - or a function returning it (only asked if needed)."""
    lay = load(user)
    std = is_standard(lay)
    ids = [c for c in map(_cid, lay["tiles"]) if c]
    cols = {}
    if ids:
        ok = _usable(ids, visible() if callable(visible) else visible)
        mine = access.computer_ids(user)
        online = {r["id"] for r in db.q("SELECT id FROM computers WHERE online=1")}
        old = {r["computer_id"] for r in db.q("SELECT DISTINCT computer_id FROM software WHERE outdated=1")}
        for i in ids:
            if i not in ok:
                continue
            e = {"id": i, "name": ok[i]["name"], "builtin": ok[i]["builtin"], "count": None, "offline": 0, "outdated": 0}
            try:
                m = set(collections_.member_ids(i))
                m = m if mine is None else m & mine
                e.update(count=len(m), offline=len(m - online), outdated=len(m & old))
            except Exception:  # noqa: BLE001 - a broken filter must not take the whole overview down
                e["error"] = True
            cols[f"c:{i}"] = e
        lay["tiles"] = [k for k in lay["tiles"] if not _cid(k) or k in cols]
        lay["hidden"] = [k for k in lay["hidden"] if k in lay["tiles"] or k in lay["cards"]]
    return {**lay, "standard": std, "collections": cols}


def summary():
    """For the diagnostic package: counts only, never names."""
    n = own = hidden = 0
    for r in db.q("SELECT value FROM user_prefs WHERE key=?", (KEY,)):
        try:
            lay = clean(json.loads(r["value"] or "{}"))
        except ValueError:
            continue
        n += 1
        own += sum(1 for k in lay["tiles"] if _cid(k))
        hidden += len(lay["hidden"])
    return {"users_customized": n, "collection_tiles": own, "hidden_entries": hidden}
