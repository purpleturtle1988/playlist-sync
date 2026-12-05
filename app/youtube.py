"""YouTube-Zugang: Lesen und Schreiben ueber die YouTube Data API v3 mit OAuth.

Gesucht wird hier nie. Die Suche laeuft ueber spotDL (ohne Login, ohne Quote).
Quote: Lesen kostet 1 Einheit pro 50 Eintraege, Hinzufuegen oder Entfernen 50.
Bei 10'000 Einheiten pro Tag sind das knapp 200 Aenderungen.
"""

import logging
import os
import random
import re
import threading
import time

import requests

from . import db

log = logging.getLogger("youtube")

API = "https://www.googleapis.com/youtube/v3"
DEVICE_URL = "https://oauth2.googleapis.com/device/code"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/youtube"
TIMEOUT = 30

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


class YouTubeError(Exception):
    pass


class QuotaExceeded(YouTubeError):
    pass


class NotConnected(YouTubeError):
    pass


def parse_video_id(text):
    """Video-ID aus einer ID oder einem Link holen. Gespeichert wird immer nur die ID."""
    text = (text or "").strip()
    if VIDEO_ID_RE.match(text):
        return text
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})", text)
    return m.group(1) if m else None


def client_creds():
    cid = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    return cid, secret


# ---------------------------------------------------------------- Geraete-Login

_device_lock = threading.Lock()


def start_device_flow():
    cid, _ = client_creds()
    if not cid:
        raise YouTubeError("GOOGLE_CLIENT_ID fehlt im Compose.")
    r = requests.post(DEVICE_URL, data={"client_id": cid, "scope": SCOPE}, timeout=TIMEOUT)
    if r.status_code != 200:
        raise YouTubeError(f"Google lehnt den Geraete-Login ab: {r.status_code} {r.text[:200]}")
    data = r.json()
    state = {
        "user_code": data["user_code"],
        "verification_url": data.get("verification_url") or data.get("verification_uri"),
        "expires_at": time.time() + int(data.get("expires_in", 1800)),
        "status": "wartet",
    }
    db.set_setting("device_flow", state)
    threading.Thread(
        target=_poll_device, args=(data["device_code"], int(data.get("interval", 5))), daemon=True
    ).start()
    return state


def _poll_device(device_code, interval):
    # Nur ein Poller gleichzeitig, sonst antwortet Google mit invalid_grant.
    if not _device_lock.acquire(blocking=False):
        return
    try:
        cid, secret = client_creds()
        while True:
            state = db.get_setting("device_flow", {}) or {}
            if time.time() > state.get("expires_at", 0):
                state["status"] = "abgelaufen"
                db.set_setting("device_flow", state)
                return
            time.sleep(interval)
            r = requests.post(
                TOKEN_URL,
                data={
                    "client_id": cid,
                    "client_secret": secret,
                    "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
                timeout=TIMEOUT,
            )
            data = r.json() if r.content else {}
            err = data.get("error")
            if r.status_code == 200 and "refresh_token" in data:
                data["expires_at"] = int(time.time()) + int(data.get("expires_in", 3600))
                db.set_setting("yt_token", data)
                state["status"] = "verbunden"
                db.set_setting("device_flow", state)
                db.add_log("info", "YouTube verbunden.")
                return
            if err == "authorization_pending":
                continue
            if err == "slow_down":
                interval += 5
                continue
            state["status"] = f"fehler: {err or r.status_code}"
            db.set_setting("device_flow", state)
            db.add_log("error", f"YouTube-Login fehlgeschlagen: {err or r.text[:200]}")
            return
    finally:
        _device_lock.release()


def is_connected():
    tok = db.get_setting("yt_token")
    return bool(tok and tok.get("refresh_token"))


def disconnect():
    db.set_setting("yt_token", None)
    db.set_setting("device_flow", None)


# ---------------------------------------------------------------- API-Client


class YouTube:
    def __init__(self):
        self.session = requests.Session()
        self.units = 0  # verbrauchte Quote in diesem Lauf (Schaetzung)

    def _token(self):
        tok = db.get_setting("yt_token")
        if not tok or not tok.get("refresh_token"):
            raise NotConnected("YouTube ist nicht verbunden.")
        if time.time() < tok.get("expires_at", 0) - 60:
            return tok["access_token"]
        cid, secret = client_creds()
        r = requests.post(
            TOKEN_URL,
            data={
                "client_id": cid,
                "client_secret": secret,
                "refresh_token": tok["refresh_token"],
                "grant_type": "refresh_token",
            },
            timeout=TIMEOUT,
        )
        if r.status_code != 200:
            raise YouTubeError(
                f"Token-Erneuerung fehlgeschlagen ({r.status_code}). YouTube neu verbinden. {r.text[:200]}"
            )
        fresh = r.json()
        tok.update(fresh)
        tok["expires_at"] = int(time.time()) + int(fresh.get("expires_in", 3600))
        db.set_setting("yt_token", tok)
        return tok["access_token"]

    def _request(self, method, path, cost, params=None, body=None, ok404=False):
        for attempt in range(5):
            headers = {"Authorization": f"Bearer {self._token()}"}
            try:
                r = self.session.request(
                    method, f"{API}/{path}", params=params, json=body, headers=headers, timeout=TIMEOUT
                )
            except requests.RequestException as e:
                if attempt < 4:
                    time.sleep(2 ** attempt + random.random())
                    continue
                raise YouTubeError(f"Netzwerkfehler: {e}") from e
            self.units += cost
            if r.status_code == 403:
                reason = _reason(r)
                if reason in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"):
                    raise QuotaExceeded("Tagesquote von YouTube aufgebraucht. Es geht morgen weiter.")
                raise YouTubeError(f"YouTube verweigert {method} {path}: {reason or r.text[:200]}")
            if r.status_code == 401:
                raise YouTubeError("YouTube lehnt den Zugang ab (401). Bitte neu verbinden.")
            if r.status_code == 404 and ok404:
                return None
            if r.status_code in (409, 429) or r.status_code >= 500:
                if attempt < 4:
                    time.sleep(2 ** attempt + random.uniform(1, 3))
                    continue
            if r.status_code >= 400:
                raise YouTubeError(f"{method} {path}: {r.status_code} {_reason(r) or r.text[:200]}")
            return r.json() if r.content else {}
        raise YouTubeError(f"{method} {path}: zu viele Wiederholungen")

    def my_playlists(self):
        out, params = [], {"part": "snippet,contentDetails", "mine": "true", "maxResults": 50}
        while True:
            data = self._request("GET", "playlists", 1, params=params)
            for p in data.get("items", []):
                out.append(
                    {
                        "id": p["id"],
                        "title": p["snippet"]["title"],
                        "count": p.get("contentDetails", {}).get("itemCount"),
                    }
                )
            if not data.get("nextPageToken"):
                return out
            params["pageToken"] = data["nextPageToken"]

    def create_playlist(self, title):
        data = self._request(
            "POST",
            "playlists",
            50,
            params={"part": "snippet,status"},
            body={"snippet": {"title": title}, "status": {"privacyStatus": "private"}},
        )
        return data["id"]

    def playlist_items(self, playlist_id):
        out = []
        params = {"part": "snippet,contentDetails", "playlistId": playlist_id, "maxResults": 50}
        while True:
            data = self._request("GET", "playlistItems", 1, params=params)
            for it in data.get("items", []):
                sn = it.get("snippet", {})
                out.append(
                    {
                        "item_id": it["id"],
                        "video_id": it.get("contentDetails", {}).get("videoId")
                        or sn.get("resourceId", {}).get("videoId"),
                        "title": sn.get("title", ""),
                        "channel": (sn.get("videoOwnerChannelTitle") or "").removesuffix(" - Topic"),
                        "position": sn.get("position"),
                    }
                )
            if not data.get("nextPageToken"):
                return out
            params["pageToken"] = data["nextPageToken"]

    def add(self, playlist_id, video_id):
        data = self._request(
            "POST",
            "playlistItems",
            50,
            params={"part": "snippet"},
            body={
                "snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                }
            },
        )
        sn = data.get("snippet", {})
        return {
            "item_id": data["id"],
            "video_id": sn.get("resourceId", {}).get("videoId", video_id),
            "title": sn.get("title", ""),
        }

    def remove(self, item_id):
        self._request("DELETE", "playlistItems", 50, params={"id": item_id}, ok404=True)


def _reason(r):
    try:
        return r.json()["error"]["errors"][0]["reason"]
    except Exception:
        return None
