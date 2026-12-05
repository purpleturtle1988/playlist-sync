# Playlist-Sync

Kleine Web-App: Spotify-Playlists bleiben die Quelle, die Titel landen 1:1 in einer YouTube-Music-Playlist.
Die Dateien auf der NAS lädt weiterhin `spotdl-sync`. Diese App zeigt nur an, welche Titel als Datei da sind.

## Regeln

- Ein Titel gilt als vorhanden, sobald er einmal zugeordnet ist (gespeicherte Video-ID und Playlist-Eintrag).
  Namen werden danach nie mehr verglichen. "Milchstrass (feat. Aaron Asteria)" bleibt, auch wenn er auf YouTube nur "Milchstrass" heisst.
- Entfernt wird nur, was die App selbst zugeordnet hat, und erst, wenn die Spotify-Track-ID in zwei vollständigen Läufen hintereinander fehlt.
- Ist der Spotify-Abruf unvollständig, wird nichts entfernt.
- Mehr als `MAX_REMOVALS` Entfernungen auf einmal oder eine stark geschrumpfte Playlist: wartet auf Bestätigung in der Oberfläche (plus ntfy-Meldung).
- Einträge auf YouTube, die zu keinem Spotify-Titel gehören, werden nur angezeigt.
- Modus "nur hinzufügen" entfernt nie etwas.

## Wie es arbeitet

- Spotify lesen und YouTube-Treffer suchen: über spotDL 4.6.0 (kein Spotify-Entwicklerzugang, kein Cookie, gleiche Suche wie spotdl-sync).
- Beim ersten Lauf übernimmt die App Einträge, die schon in der YouTube-Playlist stehen (z.B. von SongMirror), statt Duplikate anzulegen.
- YouTube schreiben: YouTube Data API v3 mit OAuth (Geräte-Login). Kosten: Hinzufügen oder Entfernen 50 Einheiten, Lesen 1 pro 50 Einträge.
  Mit 10'000 Einheiten pro Tag gehen knapp 200 Änderungen. Ist die Quote leer, macht der nächste Lauf weiter.
- Abgleich täglich zu `SYNC_TIMES` oder per Knopf. "Vorschau" zeigt, was passieren würde, ohne etwas zu ändern.

## Einstellungen (Umgebungsvariablen)

| Variable | Standard | Zweck |
|---|---|---|
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | | OAuth-Client (Typ "Fernseher und Geräte mit eingeschränkter Eingabe") |
| `SYNC_TIMES` | `05:00` | Uhrzeiten, kommagetrennt |
| `NTFY_URL` | leer | ntfy-Topic für Fehler, Bestätigungen und nicht gefundene Titel |
| `MAX_REMOVALS` | `15` | ab wie vielen Entfernungen eine Bestätigung nötig ist |
| `CONFIRM_RUNS` | `2` | wie viele Läufe ein Titel auf Spotify fehlen muss |
| `MUSIC_DIR` | `/music` | Ordner mit den Playlist-Unterordnern von spotdl-sync |

## Entwicklung

```bash
pip install -r requirements.txt pytest
python -m pytest -q tests
DATA_DIR=./data MUSIC_DIR=./music python -m uvicorn app.main:app --port 9765
```

Das Image baut GitHub Actions nach `ghcr.io/purpleturtle1988/playlist-sync` (Tag `v1.2.3` ergibt Image-Tag `1.2.3`).
