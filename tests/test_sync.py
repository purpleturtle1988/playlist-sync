"""Tests der Abgleich-Regeln mit nachgebautem Spotify und YouTube."""

import importlib
import json
from types import SimpleNamespace

import pytest


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app import db, sync, youtube

    importlib.reload(db)
    importlib.reload(youtube)
    importlib.reload(sync)
    db.init()
    db.set_setting("yt_token", {"refresh_token": "x", "access_token": "y", "expires_at": 9e12})
    with db.tx() as con:
        con.execute(
            "INSERT INTO playlists(id, name, spotify_url, yt_playlist_id, mode) VALUES(1, 'Test', 'u', 'PL1', 'mirror')"
        )
    return SimpleNamespace(db=db, sync=sync, youtube=youtube)


def song(sid, name, artists):
    return SimpleNamespace(song_id=sid, name=name, artists=artists, artist=artists[0], duration=200)


class FakeYT:
    def __init__(self, items=()):
        self.items = list(items)
        self.added, self.removed = [], []
        self.n = 0

    def playlist_items(self, pid):
        return [dict(i) for i in self.items]

    def add(self, pid, vid):
        self.n += 1
        it = {"item_id": f"new{self.n}", "video_id": vid, "title": f"Video {vid}", "channel": ""}
        self.items.append(it)
        self.added.append(vid)
        return it

    def remove(self, item_id):
        self.removed.append(item_id)
        self.items = [i for i in self.items if i["item_id"] != item_id]


def run(env, songs, yt, search=None, complete=True, **kw):
    deps = env.sync.Deps(
        fetch=lambda url: ("Test", songs, complete),
        search=search or (lambda s: "vid_" + s.song_id),
        local_file=lambda s, f: None,
        youtube_factory=lambda: yt,
    )
    return env.sync.sync_playlist(1, deps=deps, yt=yt, **kw)


def tracks(env):
    return {t["spotify_id"]: t for t in env.db.query("SELECT * FROM tracks")}


def test_adds_missing_and_keeps_mapping(env):
    yt = FakeYT()
    songs = [song("a", "Song A", ["X"]), song("b", "Song B", ["Y"])]
    r = run(env, songs, yt)
    assert r["added"] == 2 and yt.added == ["vid_a", "vid_b"]
    # Zweiter Lauf: nichts mehr zu tun, auch keine Suche
    r = run(env, songs, yt, search=lambda s: pytest.fail("darf nicht suchen"))
    assert r["added"] == 0 and r["removed"] == 0


def test_feat_name_difference_never_removes(env):
    # Milchstrass-Fall: YouTube-Titel ohne Gastkuenstler wird uebernommen und bleibt.
    yt = FakeYT([{"item_id": "i1", "video_id": "v1", "title": "Milchstrass", "channel": "Bligg"}])
    songs = [song("m", "Milchstrass (feat. Aaron Asteria)", ["Bligg", "Aaron Asteria"])]
    r = run(env, songs, yt, search=lambda s: pytest.fail("soll uebernehmen statt suchen"))
    assert r["adopted"] == 1 and yt.added == []
    for _ in range(3):
        r = run(env, songs, yt)
        assert r["removed"] == 0 and yt.removed == []
    assert tracks(env)["m"]["yt_item_id"] == "i1"


def test_removal_needs_two_complete_runs(env):
    yt = FakeYT()
    a, b = song("a", "A", ["X"]), song("b", "B", ["Y"])
    run(env, [a, b], yt)
    run(env, [a], yt)
    assert yt.removed == []  # erst 1 von 2 Laeufen
    r = run(env, [a], yt)
    assert r["removed"] == 1 and yt.removed == ["new2"]


def test_incomplete_fetch_never_removes(env):
    yt = FakeYT()
    a, b = song("a", "A", ["X"]), song("b", "B", ["Y"])
    run(env, [a, b], yt)
    for _ in range(4):
        run(env, [a], yt, complete=False)
    assert yt.removed == []


def test_shrink_guard(env):
    yt = FakeYT()
    songs = [song(str(i), f"S{i}", ["X"]) for i in range(10)]
    run(env, songs, yt)
    for _ in range(3):
        r = run(env, songs[:5], yt)  # halbe Playlist auf einen Schlag weg
    assert yt.removed == [] and r["waiting"] == 5
    r = run(env, songs[:5], yt, force_removals=True)
    assert r["removed"] == 5
    r = run(env, songs[:5], yt)  # danach normal, keine Bestaetigung mehr
    assert r["waiting"] == 0 and r["removed"] == 0


def test_many_removals_wait_for_confirmation(env, monkeypatch):
    monkeypatch.setattr(env.sync, "MAX_REMOVALS", 2)
    monkeypatch.setattr(env.sync, "SHRINK_GUARD", 0.0)
    yt = FakeYT()
    songs = [song(str(i), f"S{i}", ["X"]) for i in range(6)]
    run(env, songs, yt)
    run(env, songs[:2], yt)
    r = run(env, songs[:2], yt)
    assert r["waiting"] == 4 and yt.removed == []
    r = run(env, songs[:2], yt, force_removals=True)
    assert r["removed"] == 4


def test_append_mode_never_removes(env):
    with env.db.tx() as con:
        con.execute("UPDATE playlists SET mode = 'append'")
    yt = FakeYT()
    a, b = song("a", "A", ["X"]), song("b", "B", ["Y"])
    run(env, [a, b], yt)
    for _ in range(3):
        run(env, [a], yt)
    assert yt.removed == []


def test_foreign_items_are_never_removed(env):
    yt = FakeYT([{"item_id": "f1", "video_id": "zz", "title": "Etwas ganz anderes", "channel": "Niemand"}])
    for _ in range(3):
        run(env, [song("a", "A", ["X"])], yt)
    assert yt.removed == []
    assert [e["yt_item_id"] for e in env.db.query("SELECT * FROM extras")] == ["f1"]


def test_manually_removed_on_youtube_is_readded(env):
    yt = FakeYT()
    a = song("a", "A", ["X"])
    run(env, [a], yt)
    yt.items = []
    r = run(env, [a], yt, search=lambda s: pytest.fail("Zuordnung ist bekannt, keine Suche"))
    assert r["added"] == 1 and yt.added == ["vid_a", "vid_a"]


def test_not_found_is_reported_and_not_added(env):
    yt = FakeYT()
    r = run(env, [song("a", "A", ["X"])], yt, search=lambda s: None)
    assert r["not_found"] == 1 and yt.added == []
    assert tracks(env)["a"]["state"] == "nicht_gefunden"


def test_found_video_already_in_playlist_is_claimed(env):
    yt = FakeYT([{"item_id": "i9", "video_id": "vid_a", "title": "ganz anderer Titel", "channel": "?"}])
    r = run(env, [song("a", "A", ["X"])], yt)
    assert yt.added == [] and tracks(env)["a"]["yt_item_id"] == "i9"


def test_dry_run_changes_nothing(env):
    yt = FakeYT()
    r = run(env, [song("a", "A", ["X"])], yt, dry=True)
    assert r["added"] == 1 and yt.added == [] and tracks(env) == {}


def test_parse_video_id(env):
    p = env.youtube.parse_video_id
    assert p("dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert p("https://music.youtube.com/watch?v=dQw4w9WgXcQ&si=abc") == "dQw4w9WgXcQ"
    assert p("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert p("hallo") is None


def test_title_only_adoption_when_unique(env):
    yt = FakeYT([{"item_id": "c1", "video_id": "v9", "title": "Hallelujah", "channel": "Irgendein Cover-Kanal"}])
    r = run(env, [song("h", "Hallelujah", ["ReStyleHits"])], yt, search=lambda s: pytest.fail("soll uebernehmen"))
    assert r["adopted"] == 1 and yt.added == []


def test_title_only_not_when_ambiguous(env):
    yt = FakeYT([
        {"item_id": "c1", "video_id": "v1", "title": "Hallelujah", "channel": "A"},
        {"item_id": "c2", "video_id": "v2", "title": "Hallelujah", "channel": "B"},
    ])
    r = run(env, [song("h", "Hallelujah", ["ReStyleHits"])], yt)
    assert r["adopted"] == 0 and yt.added == ["vid_h"]


def test_artist_match_wins_over_title_only(env):
    yt = FakeYT([
        {"item_id": "c1", "video_id": "v1", "title": "Crazy", "channel": "Gnarls Barkley"},
        {"item_id": "c2", "video_id": "v2", "title": "Crazy", "channel": "ReStyleHits"},
    ])
    songs = [song("a", "Crazy", ["Unbekannt"]), song("b", "Crazy", ["ReStyleHits"])]
    run(env, songs, yt)
    assert tracks(env)["b"]["yt_item_id"] == "c2"


def test_adoption_variants(env):
    yt = FakeYT([
        {"item_id": "a1", "video_id": "v1", "title": "4x4xU", "channel": "Lainey Wilson"},
        {"item_id": "a2", "video_id": "v2", "title": "L'italiano", "channel": "Toto Cutugno"},
        {"item_id": "a3", "video_id": "v3", "title": 'Plan B (aus "Sing meinen Song, Vol. 5")', "channel": "Nemo"},
    ])
    songs = [
        song("x", "4×4×U", ["Lainey Wilson"]),
        song("y", "L'italiano - Lasciatemi Cantare", ["Toto Cutugno"]),
        song("z", 'Plan B - aus "Sing meinen Song, Vol. 5"', ["Nemo (CH)"]),
    ]
    r = run(env, songs, yt, search=lambda s: pytest.fail("soll uebernehmen"))
    assert r["adopted"] == 3 and yt.added == []
