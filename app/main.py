"""Weboberflaeche und Zeitplan."""

import datetime as dt
import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import db, sync
from . import spotify as sp
from . import youtube as ytmod

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

SYNC_TIMES = [t.strip() for t in os.getenv("SYNC_TIMES", "05:00").split(",") if t.strip()]
VERSION = os.getenv("APP_VERSION", "dev")



@asynccontextmanager
async def lifespan(_app):
    startup()
    yield


app = FastAPI(title="Playlist-Sync", docs_url=None, redoc_url=None, lifespan=lifespan)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
previews = {}  # pid -> Ergebnis der letzten Vorschau


def _fmt_ts(ts):
    if not ts:
        return "nie"
    return dt.datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")


def _artists(raw):
    try:
        return ", ".join(json.loads(raw))
    except Exception:
        return raw or ""


templates.env.filters["ts"] = _fmt_ts
templates.env.filters["artists"] = _artists


def render(request, name, **ctx):
    ctx.update(
        request=request,
        running=sync.status,
        yt_connected=ytmod.is_connected(),
        version=VERSION,
        sync_times=", ".join(SYNC_TIMES),
    )
    return templates.TemplateResponse(request, name, ctx)


def back(url="/"):
    return RedirectResponse(url, status_code=303)


# ---------------------------------------------------------------- Seiten


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    rows = db.query(
        """
        SELECT p.*,
          (SELECT COUNT(*) FROM tracks t WHERE t.playlist_id = p.id AND t.on_spotify = 1) AS n_spotify,
          (SELECT COUNT(*) FROM tracks t WHERE t.playlist_id = p.id AND t.on_spotify = 1 AND t.yt_item_id IS NOT NULL) AS n_yt,
          (SELECT COUNT(*) FROM tracks t WHERE t.playlist_id = p.id AND t.on_spotify = 1 AND t.state = 'nicht_gefunden') AS n_missing,
          (SELECT COUNT(*) FROM tracks t WHERE t.playlist_id = p.id AND t.state IN ('wartet', 'fehler')) AS n_attention,
          (SELECT COUNT(*) FROM tracks t WHERE t.playlist_id = p.id AND t.on_spotify = 1 AND t.local_file IS NOT NULL) AS n_local,
          (SELECT COUNT(*) FROM extras e WHERE e.playlist_id = p.id) AS n_extras
        FROM playlists p ORDER BY p.id
        """
    )
    return render(request, "index.html", playlists=rows)


FILTERS = {
    "alle": ("Alle auf Spotify", "t.on_spotify = 1"),
    "offen": ("Braucht dich", "(t.state IN ('nicht_gefunden', 'wartet', 'fehler') OR (t.on_spotify = 1 AND t.yt_item_id IS NULL))"),
    "uebernommen": ("Übernommen (prüfen)", "t.source = 'uebernommen' AND t.on_spotify = 1"),
    "ohne_datei": ("Ohne Datei", "t.on_spotify = 1 AND t.local_file IS NULL"),
    "weg": ("Nicht mehr auf Spotify", "t.on_spotify = 0"),
}


@app.get("/p/{pid}", response_class=HTMLResponse)
def playlist_page(request: Request, pid: int, f: str = "alle"):
    p = db.one("SELECT * FROM playlists WHERE id = ?", (pid,))
    if not p:
        raise HTTPException(404)
    f = f if f in FILTERS else "alle"
    filters = dict(FILTERS)
    if not p["yt_playlist_id"]:
        filters["offen"] = (FILTERS["offen"][0], "t.state IN ('nicht_gefunden', 'wartet', 'fehler')")
    tracks = db.query(
        f"SELECT * FROM tracks t WHERE t.playlist_id = ? AND {filters[f][1]} "
        "ORDER BY t.on_spotify DESC, t.position, t.name",
        (pid,),
    )
    counts = {
        k: db.one(f"SELECT COUNT(*) AS n FROM tracks t WHERE t.playlist_id = ? AND {cond}", (pid,))["n"]
        for k, (_, cond) in filters.items()
    }
    extras = db.query("SELECT * FROM extras WHERE playlist_id = ? ORDER BY title", (pid,))
    mine = db.query("SELECT video_id, yt_title FROM tracks WHERE playlist_id = ? AND yt_item_id IS NOT NULL", (pid,))
    mine_ids = {m["video_id"] for m in mine}
    mine_titles = {sync._norm(m["yt_title"]) for m in mine if m["yt_title"]}
    for e in extras:
        e["dup"] = e["video_id"] in mine_ids or sync._norm(e["title"]) in mine_titles
    return render(
        request, "playlist.html", p=p, tracks=tracks, f=f, filters=filters, counts=counts,
        extras=extras, preview=previews.get(pid),
    )


@app.get("/einstellungen", response_class=HTMLResponse)
def settings_page(request: Request, edit: int | None = None):
    yt_playlists, yt_error = [], None
    if ytmod.is_connected():
        try:
            yt_playlists = ytmod.YouTube().my_playlists()
        except Exception as e:
            yt_error = str(e)
    cid, secret = ytmod.client_creds()
    return render(
        request, "settings.html",
        playlists=db.query("SELECT * FROM playlists ORDER BY id"),
        edit=db.one("SELECT * FROM playlists WHERE id = ?", (edit,)) if edit else None,
        yt_playlists=yt_playlists, yt_error=yt_error,
        device=db.get_setting("device_flow"), has_client=bool(cid and secret),
        folders=_music_folders(),
    )


@app.get("/log", response_class=HTMLResponse)
def log_page(request: Request):
    rows = db.query(
        "SELECT l.*, p.name AS pname FROM log l LEFT JOIN playlists p ON p.id = l.playlist_id "
        "ORDER BY l.id DESC LIMIT 300"
    )
    return render(request, "log.html", rows=rows)


@app.get("/api/status")
def api_status():
    d = db.get_setting("device_flow") or {}
    return JSONResponse({**sync.status, "device": d.get("status"), "yt_connected": ytmod.is_connected()})


@app.get("/health")
def health():
    return {"ok": True}


# ---------------------------------------------------------------- Aktionen


@app.post("/sync")
def sync_all():
    sync.start_background(sync.run_all)
    return back()


@app.post("/p/{pid}/sync")
def sync_one(pid: int, dry: int = Form(0)):
    if dry:
        def job():
            res = sync.run_one(pid, dry=True)
            if res:
                previews[pid] = {**res, "ts": time.time()}
        sync.start_background(job)
    else:
        previews.pop(pid, None)
        sync.start_background(sync.run_one, pid)
    return back(f"/p/{pid}")


@app.post("/p/{pid}/confirm")
def confirm(pid: int):
    previews.pop(pid, None)
    sync.start_background(sync.run_one, pid, force_removals=True)
    return back(f"/p/{pid}?f=offen")


@app.post("/track/{tid}/map")
def map_track(tid: int, video: str = Form(...), back_to: str = Form("/")):
    vid = ytmod.parse_video_id(video)
    if not vid:
        raise HTTPException(400, "Keine gültige YouTube-Video-ID oder kein gültiger Link.")
    try:
        sync.set_mapping(tid, vid)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return back(back_to if back_to.startswith("/") else "/")


@app.post("/p/{pid}/extra/remove")
def extra_remove(pid: int, item: str = Form(...)):
    sync.remove_extra(pid, item)
    return back(f"/p/{pid}#extras")


@app.post("/yt/connect")
def yt_connect():
    ytmod.start_device_flow()
    return back("/einstellungen")


@app.post("/yt/disconnect")
def yt_disconnect():
    ytmod.disconnect()
    return back("/einstellungen")


@app.post("/playlists")
def save_playlist(
    name: str = Form(...),
    spotify_url: str = Form(...),
    yt_playlist: str = Form(""),
    yt_new_title: str = Form(""),
    mode: str = Form("mirror"),
    local_folder: str = Form(""),
    enabled: int = Form(0),
    pid: int | None = Form(None),
):
    try:
        url = sp.normalize_url(spotify_url)
    except sp.SpotifyError as e:
        raise HTTPException(400, str(e))
    yt_id = yt_playlist.strip() or None
    if yt_id == "__neu__":
        yt_id = ytmod.YouTube().create_playlist(yt_new_title.strip() or name.strip())
    mode = mode if mode in ("mirror", "append") else "mirror"
    with db.tx() as con:
        if pid:
            old = con.execute("SELECT spotify_url, yt_playlist_id FROM playlists WHERE id = ?", (pid,)).fetchone()
            con.execute(
                "UPDATE playlists SET name=?, spotify_url=?, yt_playlist_id=?, mode=?, local_folder=?, enabled=? WHERE id=?",
                (name.strip(), url, yt_id, mode, local_folder.strip() or None, 1 if enabled else 0, pid),
            )
            if old and (old["spotify_url"] != url or old["yt_playlist_id"] != yt_id):
                # Andere Quelle oder anderes Ziel: alte Zuordnungen gelten nicht mehr.
                con.execute("DELETE FROM tracks WHERE playlist_id = ?", (pid,))
                con.execute("DELETE FROM extras WHERE playlist_id = ?", (pid,))
                con.execute("UPDATE playlists SET last_count = NULL WHERE id = ?", (pid,))
        else:
            con.execute(
                "INSERT INTO playlists(name, spotify_url, yt_playlist_id, mode, local_folder, enabled) VALUES(?,?,?,?,?,?)",
                (name.strip(), url, yt_id, mode, local_folder.strip() or None, 1 if enabled else 0),
            )
    return back("/einstellungen")


@app.post("/p/{pid}/delete")
def delete_playlist(pid: int):
    with db.tx() as con:
        con.execute("DELETE FROM playlists WHERE id = ?", (pid,))
    return back("/einstellungen")


def _music_folders():
    try:
        return sorted(e.name for e in os.scandir(sp.MUSIC_DIR) if e.is_dir() and not e.name.startswith("."))
    except Exception:
        return []


# ---------------------------------------------------------------- Zeitplan


def _scheduler():
    last = None
    while True:
        now = dt.datetime.now()
        key = now.strftime("%Y-%m-%d %H:%M")
        if now.strftime("%H:%M") in SYNC_TIMES and key != last:
            last = key
            log.info("Geplanter Abgleich startet")
            sync.start_background(sync.run_all)
        time.sleep(20)


def startup():
    db.init()
    with db.tx() as con:  # Status nach einem Neustart aufraeumen
        con.execute("UPDATE tracks SET note = NULL WHERE note = 'Wartet auf YouTube-Quote.' AND yt_item_id IS NOT NULL")
    threading.Thread(target=_scheduler, daemon=True).start()
    log.info("Playlist-Sync %s bereit, Abgleich: %s", VERSION, ", ".join(SYNC_TIMES) or "nur per Knopf")
