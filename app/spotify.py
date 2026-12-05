"""Spotify lesen und YouTube-Treffer suchen, beides ueber spotDL.

spotDL liest Playlists ohne Spotify-Entwicklerzugang und ohne Cookie. Gesucht
wird mit derselben Logik, mit der spotdl-sync die Dateien laedt.
"""

import logging
import os
import re
import threading

log = logging.getLogger("spotify")

_init_lock = threading.Lock()
_ready = False
_ytm = None

MUSIC_DIR = os.getenv("MUSIC_DIR", "/music")
FILE_TEMPLATE = os.getenv("FILE_TEMPLATE", "{artists} - {title}.{output-ext}")
FILE_EXT = os.getenv("FILE_EXT", "m4a")

PLAYLIST_RE = re.compile(r"open\.spotify\.com/(?:intl-[a-z]+/)?playlist/([A-Za-z0-9]+)")


class SpotifyError(Exception):
    pass


def _init():
    global _ready, _ytm
    with _init_lock:
        if _ready:
            return
        from spotdl.providers.audio import YouTubeMusic
        from spotdl.utils.config import DEFAULT_CONFIG
        from spotdl.utils.spotify import SpotifyClient

        class _Search(YouTubeMusic):
            # Bei gleich guten Treffern holt spotDL die Aufrufzahlen per yt-dlp.
            # Das scheitert auf der NAS (Bot-Pruefung). Dann zaehlt nur die Trefferqualitaet.
            def get_views(self, url):
                try:
                    return super().get_views(url) or 0
                except Exception:
                    return 0

        SpotifyClient.init(
            client_id=DEFAULT_CONFIG["client_id"], client_secret=DEFAULT_CONFIG["client_secret"]
        )
        _ytm = _Search()
        _ready = True


def normalize_url(url):
    m = PLAYLIST_RE.search(url or "")
    if not m:
        raise SpotifyError("Das ist kein Spotify-Playlist-Link.")
    return f"https://open.spotify.com/playlist/{m.group(1)}"


def fetch_playlist(url):
    """Liefert (name, songs, vollstaendig). songs sind spotDL-Song-Objekte."""
    _init()
    from spotdl.types.playlist import Playlist

    try:
        pl = Playlist.from_url(normalize_url(url), fetch_songs=False)
    except Exception as e:
        raise SpotifyError(f"Spotify-Playlist nicht lesbar: {e}") from e
    songs = [s for s in pl.songs if getattr(s, "song_id", None)]
    complete = len(songs) == len(pl.urls) and len(songs) > 0
    return pl.name, songs, complete


def search_video(song):
    """YouTube-Video-ID fuer einen Song, oder None."""
    _init()
    from .youtube import parse_video_id

    try:
        url = _ytm.search(song)
    except Exception as e:
        log.warning("Suche fehlgeschlagen fuer %s - %s: %s", song.artist, song.name, e)
        return None
    return parse_video_id(url) if url else None


def local_file(song, folder):
    """Dateiname so, wie spotdl-sync ihn schreibt. None, wenn die Datei fehlt."""
    if not folder:
        return None
    from spotdl.utils.formatter import create_file_name

    try:
        path = create_file_name(song, os.path.join(MUSIC_DIR, folder, FILE_TEMPLATE), FILE_EXT)
    except Exception:
        return None
    return path.name if path.exists() else None
