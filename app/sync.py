"""Der eigentliche Abgleich Spotify -> YouTube Music.

Regeln:
1. Ein Spotify-Titel gilt als vorhanden, sobald er einmal einem YouTube-Eintrag
   zugeordnet wurde (gespeicherte Video-ID und Playlist-Eintrag-ID). Namen werden
   danach nie mehr verglichen.
2. Entfernt wird nur, was diese App selbst zugeordnet hat, und nur, wenn die
   Spotify-Track-ID in zwei vollstaendigen Laeufen hintereinander fehlt.
3. Ist der Spotify-Abruf unvollstaendig, wird in diesem Lauf nichts entfernt
   und auch nicht weitergezaehlt.
4. Mehr als MAX_REMOVALS Entfernungen auf einmal, oder eine Playlist, die
   deutlich geschrumpft ist (mehr als 20 % und mehr als 3 Titel weniger als beim
   groessten bisher gesehenen Stand), warten auf eine Bestaetigung.
5. Eintraege auf YouTube, die keinem Spotify-Titel gehoeren, werden nur
   angezeigt und nie automatisch geloescht.
"""

import json
import logging
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable

import requests

from . import db
from . import spotify as sp
from . import youtube as ytmod

log = logging.getLogger("sync")

MAX_REMOVALS = int(os.getenv("MAX_REMOVALS", "15"))
CONFIRM_RUNS = int(os.getenv("CONFIRM_RUNS", "2"))
SHRINK_GUARD = float(os.getenv("SHRINK_GUARD", "0.8"))
NTFY_URL = os.getenv("NTFY_URL", "").strip()


@dataclass
class Deps:
    fetch: Callable = sp.fetch_playlist
    search: Callable = sp.search_video
    local_file: Callable = sp.local_file
    youtube_factory: Callable = ytmod.YouTube


# ---------------------------------------------------------------- Status

_run_lock = threading.Lock()
status = {"running": False, "current": None, "started": None}


def is_running():
    return status["running"]


# ---------------------------------------------------------------- Hilfen

_BRACKETS = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_SUFFIX = re.compile(
    r"\s-\s.*(remaster|version|edit|mix|live|radio|single|from|with|feat).*$", re.IGNORECASE
)


def _norm(text):
    text = (text or "").replace("×", "x")
    text = unicodedata.normalize("NFKD", text).casefold()
    return re.sub(r"[^0-9a-zÀ-ɏ]+", "", "".join(c for c in text if not unicodedata.combining(c)))


def _core_title(title):
    t = _BRACKETS.sub(" ", title or "")
    t = _SUFFIX.sub(" ", t)
    t = re.sub(r"\b(feat|ft)\.?\s.*$", " ", t, flags=re.IGNORECASE)
    return _norm(t)


def adopt_match(track, items, strict=True):
    """Nur fuer die Erst-Uebernahme bestehender YouTube-Eintraege (z.B. aus SongMirror).

    Ein Fehlgriff fuehrt hoechstens dazu, dass ein Titel als vorhanden gilt. Geloescht
    wird ueber diesen Vergleich nie etwas.
    """
    core = _core_title(track["name"])
    if len(core) < 2:
        return None
    full = _norm(track["name"])
    head = _core_title(track["name"].split(" - ")[0])  # "L'italiano - Lasciatemi Cantare" -> "L'italiano"
    artists = [_norm(_BRACKETS.sub(" ", a)) for a in json.loads(track["artists"])]
    artists = [a for a in artists if a]
    title_only = []
    for it in items:
        hay_title = _norm(it["title"])
        hay_all = hay_title + _norm(it["channel"])
        it_core = _core_title(it["title"])
        title_ok = (core == it_core or full == hay_title or (len(core) >= 4 and core in hay_title)
                    or (len(head) >= 4 and head == it_core))
        if not title_ok:
            continue
        if any(a in hay_all for a in artists):
            return it
        if core == it_core or full == hay_title:
            title_only.append(it)
    if not strict and len(title_only) == 1 and len(core) >= 4:
        # Kuenstler steht auf YouTube anders (Kanalname, Cover-Kanal). Nur wenn eindeutig.
        return title_only[0]
    return None


def notify(title, body, priority=3):
    if not NTFY_URL:
        return
    try:
        requests.post(
            NTFY_URL,
            data=body.encode("utf-8"),
            headers={"Title": title.encode("utf-8"), "Priority": str(priority), "Tags": "musical_note"},
            timeout=15,
        )
    except Exception as e:
        log.warning("ntfy fehlgeschlagen: %s", e)


# ---------------------------------------------------------------- Abgleich


def sync_playlist(pid, dry=False, force_removals=False, deps=None, yt=None):
    """Gleicht eine Playlist ab. Gibt eine Zusammenfassung mit Plan zurueck."""
    deps = deps or Deps()
    p = db.one("SELECT * FROM playlists WHERE id = ?", (pid,))
    if not p:
        raise ValueError("Playlist nicht gefunden")
    res = {
        "playlist": p["name"],
        "dry": dry,
        "plan": [],
        "added": 0,
        "adopted": 0,
        "removed": 0,
        "waiting": 0,
        "not_found": 0,
        "errors": [],
        "spotify": 0,
        "safe": True,
    }

    def plan(msg):
        res["plan"].append(msg)

    # 1. Spotify lesen
    try:
        sp_name, songs, complete = deps.fetch(p["spotify_url"])
    except Exception as e:
        res["errors"].append(str(e))
        _finish(p, res, None, dry)
        return res
    res["spotify"] = len(songs)
    base = p["last_count"] or 0
    shrink = bool(base) and len(songs) < SHRINK_GUARD * base and base - len(songs) > 3
    safe = complete
    res["safe"] = safe
    if not complete:
        plan("Spotify-Abruf unvollstaendig: in diesem Lauf wird nichts entfernt.")
    elif shrink:
        plan(f"Playlist ist von {base} auf {len(songs)} Titel geschrumpft: Entfernen nur mit Bestaetigung.")

    now = time.time()
    existing = {r["spotify_id"]: r for r in db.query("SELECT * FROM tracks WHERE playlist_id = ?", (pid,))}
    tracks, songs_by_id, seen = [], {}, set()
    for pos, s in enumerate(songs):
        if s.song_id in seen:
            continue
        seen.add(s.song_id)
        t = dict(existing.get(s.song_id) or {
            "id": None, "playlist_id": pid, "spotify_id": s.song_id, "video_id": None,
            "yt_item_id": None, "yt_title": None, "source": None, "state": "neu", "note": None,
            "first_seen": now, "missing_runs": 0,
        })
        t.update(
            name=s.name, artists=json.dumps(list(s.artists), ensure_ascii=False),
            duration=getattr(s, "duration", None), position=pos, on_spotify=1, missing_runs=0,
            local_file=deps.local_file(s, p["local_folder"]),
        )
        if t["state"] in ("entfernt", "wartet"):
            t["state"], t["note"] = ("ok" if t["yt_item_id"] else "neu"), None
        songs_by_id[s.song_id] = s
        tracks.append(t)
    for sid, r in existing.items():
        if sid in seen:
            continue
        t = dict(r)
        t["on_spotify"] = 0
        if safe:
            t["missing_runs"] = (t["missing_runs"] or 0) + 1
        tracks.append(t)

    # 2. YouTube abgleichen
    extras = None
    yt_ready = bool(p["yt_playlist_id"]) and ytmod.is_connected()
    if p["yt_playlist_id"] and not yt_ready:
        plan("YouTube ist nicht verbunden: nur Spotify und Dateien geprueft.")
    if yt_ready:
        try:
            yt = yt or deps.youtube_factory()
            items = yt.playlist_items(p["yt_playlist_id"])
        except Exception as e:
            res["errors"].append(f"YouTube-Playlist nicht lesbar: {e}")
            yt_ready = False
    if yt_ready:
        by_item = {i["item_id"]: i for i in items}
        claimed = set()
        for t in tracks:
            if not t["yt_item_id"]:
                continue
            if t["yt_item_id"] in by_item:
                claimed.add(t["yt_item_id"])
                t["yt_title"] = by_item[t["yt_item_id"]]["title"]
            else:
                # Auf YouTube von Hand entfernt. Ist er noch auf Spotify, kommt er wieder rein.
                t["yt_item_id"] = None
                if t["on_spotify"]:
                    plan(f"Fehlt auf YouTube, wird wieder hinzugefuegt: {_label(t)}")

        def unclaimed():
            return [i for i in items if i["item_id"] not in claimed]

        def claim(t, it, source):
            claimed.add(it["item_id"])
            t.update(yt_item_id=it["item_id"], video_id=it["video_id"], yt_title=it["title"], state="ok", note=None)
            if source:
                t["source"] = source
            res["adopted"] += 1
            plan(f"Uebernommen: {_label(t)}  ->  {it['title']}")

        quota_hit = False
        todo = sorted([t for t in tracks if t["on_spotify"] and not t["yt_item_id"]], key=lambda t: t["position"])
        # Bestehende YouTube-Eintraege zuerst uebernehmen: erst Titel + Kuenstler,
        # danach eindeutiger Titel allein. So entstehen keine Duplikate.
        for strict in (True, False):
            for t in todo:
                if t["yt_item_id"]:
                    continue
                if t["video_id"]:
                    it = next((i for i in unclaimed() if i["video_id"] == t["video_id"]), None)
                    if it:
                        claim(t, it, None)
                    continue
                it = adopt_match(t, unclaimed(), strict=strict)
                if it:
                    claim(t, it, "uebernommen")
        for t in todo:
            if t["yt_item_id"]:
                continue
            if not t["video_id"]:
                vid = deps.search(songs_by_id[t["spotify_id"]])
                if not vid:
                    if t["state"] != "nicht_gefunden":
                        res["not_found"] += 1
                    t["state"], t["note"] = "nicht_gefunden", "Kein passendes Video gefunden. Video-ID von Hand eintragen."
                    plan(f"Nicht gefunden: {_label(t)}")
                    continue
                t["video_id"], t["source"] = vid, "suche"
            same = next((i for i in unclaimed() if i["video_id"] == t["video_id"]), None)
            if same:
                claim(t, same, None)
                continue
            if dry:
                plan(f"Hinzufuegen: {_label(t)}  ->  https://music.youtube.com/watch?v={t['video_id']}")
                res["added"] += 1
                continue
            if quota_hit:
                t["state"], t["note"] = "neu", "Wartet auf YouTube-Quote."
                continue
            try:
                added = yt.add(p["yt_playlist_id"], t["video_id"])
                claimed.add(added["item_id"])
                items.append({**added, "channel": "", "position": None})
                t.update(yt_item_id=added["item_id"], yt_title=added["title"], state="ok", note=None)
                res["added"] += 1
                plan(f"Hinzugefuegt: {_label(t)}")
            except ytmod.QuotaExceeded as e:
                quota_hit = True
                res["errors"].append(str(e))
                t["state"], t["note"] = "neu", "Wartet auf YouTube-Quote."
            except ytmod.YouTubeError as e:
                t["state"], t["note"] = "fehler", str(e)[:300]
                res["errors"].append(f"{_label(t)}: {e}")

        # 3. Entfernen (nur 1:1-Modus, nur eigene Zuordnungen)
        gone = [t for t in tracks if not t["on_spotify"] and t["yt_item_id"]]
        if p["mode"] == "mirror" and gone:
            ready = [t for t in gone if t["missing_runs"] >= CONFIRM_RUNS] if safe else []
            for t in gone:
                if t not in ready:
                    t["note"] = f"Nicht mehr auf Spotify ({t['missing_runs']}/{CONFIRM_RUNS} Laeufe)."
            if ready and (len(ready) > MAX_REMOVALS or shrink) and not force_removals:
                for t in ready:
                    t["state"], t["note"] = "wartet", "Entfernen wartet auf Bestaetigung."
                res["waiting"] = len(ready)
                plan(f"{len(ready)} Titel sollen entfernt werden. Das ist ungewoehnlich viel: bitte bestaetigen.")
            else:
                for t in ready:
                    if dry:
                        plan(f"Entfernen: {_label(t)}")
                        res["removed"] += 1
                        continue
                    if quota_hit:
                        break
                    try:
                        yt.remove(t["yt_item_id"])
                        claimed.discard(t["yt_item_id"])
                        t.update(yt_item_id=None, state="entfernt", note="Auf Spotify entfernt.")
                        res["removed"] += 1
                        plan(f"Entfernt: {_label(t)}")
                    except ytmod.QuotaExceeded as e:
                        quota_hit = True
                        res["errors"].append(str(e))
                    except ytmod.YouTubeError as e:
                        res["errors"].append(f"{_label(t)}: {e}")
        elif gone:
            for t in gone:
                t["note"] = "Nicht mehr auf Spotify. Modus 'nur hinzufuegen': bleibt auf YouTube."

        extras = [i for i in items if i["item_id"] not in claimed]
        if extras:
            plan(f"{len(extras)} Eintraege auf YouTube gehoeren zu keinem Spotify-Titel (nur angezeigt, nie automatisch geloescht):")
            mine = {(i["video_id"]) for i in items if i["item_id"] in claimed}
            mine_titles = {_norm(i["title"]) for i in items if i["item_id"] in claimed}
            for e in sorted(extras, key=lambda e: e["title"].casefold()):
                dup = e["video_id"] in mine or _norm(e["title"]) in mine_titles
                plan(f"  Nur auf YouTube{' (Duplikat)' if dup else ''}: {e['title']}"
                     + (f"  ({e['channel']})" if e["channel"] else ""))

    for t in tracks:
        if not t["on_spotify"] and not t["yt_item_id"]:
            t["state"] = "entfernt"

    if not dry:
        _save(pid, tracks, extras)
        if complete:
            # Die Basis sinkt erst, wenn die Entfernungen wirklich durch sind.
            pending = any(not t["on_spotify"] and t["yt_item_id"] for t in tracks) and bool(p["yt_playlist_id"])
            new_base = max(base, len(songs)) if pending else len(songs)
            with db.tx() as con:
                con.execute("UPDATE playlists SET last_count = ? WHERE id = ?", (new_base, pid))
    _finish(p, res, sp_name, dry)
    return res


def _label(t):
    return f"{', '.join(json.loads(t['artists']))} - {t['name']}"


def _save(pid, tracks, extras):
    cols = [
        "spotify_id", "name", "artists", "duration", "position", "on_spotify", "missing_runs",
        "video_id", "yt_item_id", "yt_title", "source", "state", "note", "local_file", "first_seen",
    ]
    now = time.time()
    with db.tx() as con:
        for t in tracks:
            vals = [t.get(c) for c in cols]
            con.execute(
                f"INSERT INTO tracks(playlist_id, {', '.join(cols)}, updated) "
                f"VALUES(?, {', '.join('?' * len(cols))}, ?) "
                f"ON CONFLICT(playlist_id, spotify_id) DO UPDATE SET "
                + ", ".join(f"{c} = excluded.{c}" for c in cols if c not in ("spotify_id", "first_seen"))
                + ", updated = excluded.updated",
                [pid, *vals, now],
            )
        if extras is not None:
            con.execute("DELETE FROM extras WHERE playlist_id = ?", (pid,))
            con.executemany(
                "INSERT OR REPLACE INTO extras(playlist_id, yt_item_id, video_id, title, channel) VALUES(?,?,?,?,?)",
                [(pid, e["item_id"], e["video_id"], e["title"], e["channel"]) for e in extras],
            )


def _finish(p, res, sp_name, dry):
    pid = p["id"]
    parts = [f"Spotify {res['spotify']}"]
    for key, word in (("added", "hinzugefuegt"), ("adopted", "uebernommen"), ("removed", "entfernt"),
                      ("waiting", "warten auf OK"), ("not_found", "neu nicht gefunden")):
        if res[key]:
            parts.append(f"{res[key]} {word}")
    if res["errors"]:
        parts.append(f"{len(res['errors'])} Fehler")
    summary = ("Vorschau: " if dry else "") + ", ".join(parts)
    res["summary"] = summary
    if dry:
        return
    level = "error" if res["errors"] else "info"
    db.add_log(level, summary, pid)
    for e in res["errors"][:20]:
        db.add_log("error", e, pid)
    with db.tx() as con:
        con.execute(
            "UPDATE playlists SET last_sync = ?, last_status = ? WHERE id = ?",
            (time.time(), summary, pid),
        )
    log.info("[%s] %s", p["name"], summary)
    if res["errors"]:
        notify(f"Playlist-Sync {p['name']}: Fehler", "\n".join(res["errors"][:10]), 4)
    elif res["waiting"]:
        notify(f"Playlist-Sync {p['name']}: Bestaetigung noetig",
               f"{res['waiting']} Titel sollen von YouTube entfernt werden. Bitte in der App bestaetigen.", 4)
    elif res["not_found"]:
        notify(f"Playlist-Sync {p['name']}", f"{res['not_found']} neue Titel nicht gefunden. Bitte in der App zuordnen.")


# ---------------------------------------------------------------- Aufrufe aus der Oberflaeche


def run_all(dry=False):
    results = []
    with _lock_or_none() as ok:
        if not ok:
            return None
        for p in db.query("SELECT id, name FROM playlists WHERE enabled = 1 ORDER BY id"):
            status["current"] = p["name"]
            try:
                results.append(sync_playlist(p["id"], dry=dry))
            except Exception as e:
                log.exception("Sync fehlgeschlagen")
                db.add_log("error", f"Unerwarteter Fehler: {e}", p["id"])
                results.append({"playlist": p["name"], "summary": f"Fehler: {e}", "plan": [], "errors": [str(e)]})
    return results


def run_one(pid, dry=False, force_removals=False):
    with _lock_or_none() as ok:
        if not ok:
            return None
        p = db.one("SELECT name FROM playlists WHERE id = ?", (pid,))
        status["current"] = p["name"] if p else None
        try:
            return sync_playlist(pid, dry=dry, force_removals=force_removals)
        except Exception as e:
            log.exception("Sync fehlgeschlagen")
            db.add_log("error", f"Unerwarteter Fehler: {e}", pid)
            return {"playlist": status["current"], "summary": f"Fehler: {e}", "plan": [], "errors": [str(e)]}


class _lock_or_none:
    def __enter__(self):
        self.ok = _run_lock.acquire(blocking=False)
        if self.ok:
            status.update(running=True, started=time.time(), current=None)
        return self.ok

    def __exit__(self, *exc):
        if self.ok:
            status.update(running=False, current=None)
            _run_lock.release()
        return False


def start_background(fn, *args, **kwargs):
    if is_running():
        return False
    threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True).start()
    return True


def set_mapping(track_id, video_id):
    """Handzuordnung: alte eigene Zuordnung auf YouTube ersetzen, neue ID speichern."""
    t = db.one("SELECT t.*, p.yt_playlist_id FROM tracks t JOIN playlists p ON p.id = t.playlist_id WHERE t.id = ?",
               (track_id,))
    if not t:
        raise ValueError("Titel nicht gefunden")
    with _lock_or_none() as ok:
        if not ok:
            raise RuntimeError("Gerade laeuft ein Abgleich. Bitte kurz warten.")
        item_id, title, state, note = t["yt_item_id"], t["yt_title"], "neu", None
        try:
            if t["yt_playlist_id"] and ytmod.is_connected():
                yt = ytmod.YouTube()
                if item_id and t["video_id"] != video_id:
                    yt.remove(item_id)
                    item_id, title = None, None
                if not item_id and t["on_spotify"]:
                    added = yt.add(t["yt_playlist_id"], video_id)
                    item_id, title, state = added["item_id"], added["title"], "ok"
        except ytmod.YouTubeError as e:
            note = f"YouTube: {e}"[:300]
        with db.tx() as con:
            con.execute(
                "UPDATE tracks SET video_id = ?, yt_item_id = ?, yt_title = ?, source = 'hand', state = ?, "
                "note = ?, updated = ? WHERE id = ?",
                (video_id, item_id, title, "ok" if item_id else "neu", note, time.time(), track_id),
            )
            if item_id:
                con.execute("DELETE FROM extras WHERE playlist_id = ? AND yt_item_id = ?", (t["playlist_id"], item_id))
        db.add_log("info", f"Handzuordnung: {t['name']} -> {video_id}", t["playlist_id"])


def remove_extra(pid, item_id):
    row = db.one("SELECT * FROM extras WHERE playlist_id = ? AND yt_item_id = ?", (pid, item_id))
    if not row:
        raise ValueError("Eintrag nicht gefunden")
    ytmod.YouTube().remove(item_id)
    with db.tx() as con:
        con.execute("DELETE FROM extras WHERE playlist_id = ? AND yt_item_id = ?", (pid, item_id))
    db.add_log("info", f"Von YouTube entfernt (Extra): {row['title']}", pid)
