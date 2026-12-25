import csv
import shutil
import time
import wave
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from mutagen.id3 import TALB, TDRC, TIT2, TPE1, TRCK, TXXX
from mutagen.wave import WAVE

from musicdup.__main__ import create_app
from musicdup.library import Library


def album(folder, count=3, title="Animals", release="abc", total=3):
    folder.mkdir(parents=True)
    for i in range(1, count + 1):
        path = folder / f"{i}.wav"
        with wave.open(str(path), "wb") as w:
            w.setparams((1, 2, 8000, 0, "NONE", "none"))
            w.writeframes(bytes(16000))
        audio = WAVE(path)
        audio.add_tags()
        for tag in [
            TALB(text=title),
            TIT2(text=f"Song {i}"),
            TPE1(text="Pink Floyd"),
            TRCK(text=f"{i}/{total}"),
            TXXX(desc="MusicBrainz Album Id", text=release),
        ]:
            audio.tags.add(tag)
        audio.save()


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / "music"
    album(root / "a")
    shutil.copytree(root / "a", root / "b")
    return Library(root, tmp_path / "state", 2)


def scan(lib):
    lib.scan()
    lib.refresh()
    return next(iter(lib.results))


def test_state_inside_library(tmp_path):
    root = tmp_path / "music"
    album(root / "a")
    shutil.copytree(root / "a", root / "b")
    album(root / "$RECYCLE.BIN" / "old")
    with pytest.raises(ValueError):
        Library(root, root / "a" / "state", 2)
    lib = Library(root, root / ".musicdup", 2)
    key = scan(lib)
    lib.act(key, "quarantine", 1)
    lib.scan()
    lib.refresh()
    assert not lib.results
    assert len(list(lib.db.execute("SELECT path FROM albums"))) == 1
    lib.act(lib.history[0]["id"], "restore")
    assert (root / "a").exists() and (root / "b").exists()


def test_candidates(lib):
    album(lib.root / "short", 2)
    album(lib.root / "remix", title="Animals (2018 Remix)")
    album(lib.root / "other", release="xyz")
    g = lib.detail(scan(lib))
    assert g["confidence"] == "Incomplete"
    assert [a["path"] for a in g["copies"]] == ["a", "b", "short"]
    assert g["copies"][0]["tracks"][0]["sec"] == 1
    with pytest.raises(ValueError):
        lib.act(g["id"], "quarantine", 2)
    lib.act(g["id"], "merge", 2)
    assert (lib.root / "short/3.wav").exists()
    lib.refresh()
    assert next(iter(lib.results.values()))["confidence"] == "High"


def test_cache_and_decision(lib):
    key = scan(lib)
    lib.act(key, "distinct")
    with patch("musicdup.library.read", side_effect=AssertionError):
        lib.scan()
    lib.refresh()
    assert not lib.results
    lib.act("", "reset")
    assert scan(lib) == key
    (lib.root / "b/1.wav").write_bytes(b"broken")
    scan(lib)
    assert lib.stats["unreadable"] == 1
    assert next(iter(lib.results.values()))["copies"][0]["path"] == "a"


def test_quarantine(lib):
    (lib.root / "b/log.txt").write_text("rip")
    key = scan(lib)
    lib.act(key, "quarantine")
    assert not (lib.root / "b").exists()
    reopened = Library(lib.root, lib.state, 2)
    uid = reopened.history[0]["id"]
    (lib.root / "b").mkdir()
    with pytest.raises(ValueError):
        reopened.act(uid, "restore")
    (lib.root / "b").rmdir()
    reopened.act(uid, "restore")
    assert (lib.root / "b/log.txt").read_text() == "rip"
    assert scan(reopened) == key


def test_stale(lib):
    key = scan(lib)
    (lib.root / "b/notes.xyz").write_text("new")
    with pytest.raises(ValueError):
        lib.act(key, "quarantine")
    with pytest.raises(ValueError):
        lib.act(scan(lib), "quarantine")
    assert (lib.root / "b").exists()


def test_api(lib):
    client = TestClient(create_app(lib))
    assert client.get("/").status_code == 200
    assert client.post("/action?action=scan").status_code == 403
    assert client.post("/action?action=scan", headers={"X-Musicdup": "1"}).is_success
    for _ in range(100):
        state = client.get("/status").json()
        if not state["busy"]:
            break
        time.sleep(0.02)
    assert not state["error"]
    assert (
        client.get("/group/" + state["groups"][0]["id"]).json()["confidence"] == "High"
    )


def test_allowed_hosts(lib):
    local = TestClient(create_app(lib), base_url="http://192.168.1.20")
    assert local.get("/").status_code == 400
    lan = TestClient(create_app(lib, ["192.168.1.20"]), base_url="http://192.168.1.20")
    assert lan.get("/").status_code == 200
    assert lan.get("/", headers={"Host": "evil.example"}).status_code == 400


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_auto(lib):
    key = scan(lib)
    lib.act("", "auto")
    assert (lib.root / "b").exists()
    lib.act(key, "verify")
    lib.refresh()
    lib.act("", "auto")
    assert not (lib.root / "b").exists()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_encodings(lib):
    import subprocess

    for name, extension, opts in [
        ("Lossless", "flac", []),
        ("Medium", "mp3", ["-b:a", "320k"]),
        ("Low", "mp3", ["-b:a", "128k"]),
    ]:
        folder = lib.root / name
        folder.mkdir()
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=4",
                "-metadata",
                "album=The Wall",
                "-metadata",
                "artist=Pink Floyd",
                "-metadata",
                "title=Intro",
                "-metadata",
                "track=1",
                *opts,
                str(folder / ("1." + extension)),
            ],
            check=True,
        )
    scan(lib)
    g = next(g for g in lib.results.values() if g["album"] == "The Wall")
    assert [a["path"] for a in g["copies"]] == ["Lossless", "Medium", "Low"]


def test_discs_and_directory_hints(lib):
    for folder in ["one", "two", "2018 Remix"]:
        for disc in ["Disc 1", "Disc 2"]:
            album(lib.root / folder / disc, title="Echoes")
    scan(lib)
    g = next(g for g in lib.results.values() if g["album"] == "Echoes")
    assert [a["path"] for a in g["copies"]] == ["one", "two"]
    assert g["copies"][0]["count"] == 6
    lib.act(g["id"], "quarantine")
    lib.refresh()
    lib.act(lib.history[0]["id"], "restore")
    assert (lib.root / "two/Disc 2/2.wav").is_file()


def test_fingerprint_only_for_review(lib):
    key = scan(lib)
    with (
        patch("musicdup.library.shutil.which", return_value="fpcalc"),
        patch("musicdup.library.fingerprint", return_value=[1, 2, 3]) as fp,
    ):
        with pytest.raises(ValueError):
            lib.act(key, "fingerprint")
        fp.assert_not_called()
        album(lib.root / "partial", count=2)
        key = scan(lib)
        lib.act(key, "fingerprint")
        assert lib.detail(key)["copies"][1]["tracks"][0]["similarity"] == 100


def test_duration_mismatch(lib):
    from musicdup.catalog import match

    scan(lib)
    a, b = lib.cache["a"][0][0], lib.cache["b"][0][0]
    assert match(a, b)
    b["positions"]["1.1"] = ("song 1", 10, "pink floyd")
    assert not match(a, b)


def test_bundled_tools_precede_path(tmp_path, monkeypatch):
    from musicdup import library

    monkeypatch.setattr(library, "__file__", str(tmp_path / "library.py"))
    tools = tmp_path / "tools"
    tools.mkdir()
    with patch("musicdup.library.shutil.which", return_value="/external/tool"):
        for name in ("fpcalc", "ffmpeg"):
            assert library.audio_tool(name) == "/external/tool"
            binary = tools / (name + ".exe")
            binary.touch()
            assert library.audio_tool(name) == str(binary.resolve())


FIRST = [
    ("The Old Stuff", 12),
    ("That Ol' Wind", 22),
    ("Rollin'", 8),
    ("It's Midnight Cinderella", 2),
    ("Ireland", 5),
]
SECOND = [
    ("The Old Stuff", 12),
    ("That Ol\u2019 Wind", 23),
    ("Rollin\u2019", 4),
    ("To Make You Feel My Love", 15),
    ("It\u2019s Midnight Cinderella", 4),
    ("Ireland", 5),
]


def release(folder, tracks, mb="", prefix="", rate=8000, year="1995"):
    folder.mkdir(parents=True, exist_ok=True)
    for i, (title, seconds) in enumerate(tracks, 1):
        path = folder / f"{prefix}{i:02} {title}.wav"
        with wave.open(str(path), "wb") as w:
            w.setparams((1, 1, rate, 0, "NONE", "none"))
            w.writeframes(bytes(rate * seconds))
        audio = WAVE(path)
        audio.add_tags()
        for tag in [
            TALB(text="Fresh Horses"),
            TIT2(text=title),
            TPE1(text="Garth Brooks"),
            TRCK(text=f"{i}/{len(tracks)}"),
            TDRC(text=year),
        ]:
            audio.tags.add(tag)
        if mb:
            audio.tags.add(TXXX(desc="MusicBrainz Album Id", text=mb))
        audio.save()


@pytest.fixture
def horses(tmp_path):
    (tmp_path / "music").mkdir()
    return Library(tmp_path / "music", tmp_path / "state", 2)


def names(folder):
    return sorted(p.name for p in folder.rglob("*") if p.is_file())


@pytest.mark.parametrize("mb", [("one", "two"), ("", "")])
def test_versions_in_one_folder(horses, mb):
    folder = horses.root / "Fresh Horses"
    release(folder, FIRST, mb[0], "a ")
    release(folder, SECOND, mb[1], "b ")
    (folder / "notes.xyz").write_text("keep")
    before = names(folder)
    g = horses.detail(scan(horses))
    assert len(horses.results) == 1 and g["confidence"] == "Versions"
    assert [a["count"] for a in g["copies"]] == [6, 5]
    assert g["savings"] == g["copies"][1]["size"]
    horses.act(g["id"], "quarantine")
    left = names(folder)
    assert len(left) == 7 and sum(n.startswith("a ") for n in left) == 0
    horses.refresh()
    assert not horses.results
    horses.act(horses.history[0]["id"], "restore")
    assert names(folder) == before
    assert scan(horses) == g["id"]
    assert not horses.history


def test_unique_songs_stay(horses):
    folder = horses.root / "Fresh Horses"
    release(folder, FIRST, "one", "a ")
    release(folder, SECOND, "two", "b ")
    g = horses.detail(scan(horses))
    assert len(g["replaceable"][1][0]) == 5
    horses.act(g["id"], "quarantine", 1)
    assert names(folder) == sorted(
        [f"a {i:02} {t}.wav" for i, (t, _) in enumerate(FIRST, 1)]
        + ["b 04 To Make You Feel My Love.wav"]
    )


def test_versions_in_two_folders(horses):
    release(horses.root / "old", FIRST, "one")
    release(horses.root / "new", SECOND, "two", year="2005")
    g = horses.detail(scan(horses))
    assert g["confidence"] == "Versions"
    assert [a["path"] for a in g["copies"]] == ["new", "old"]
    with pytest.raises(ValueError):
        horses.act(g["id"], "merge", 1)
    horses.act(g["id"], "quarantine")
    assert not (horses.root / "old").exists()
    horses.refresh()
    horses.act(horses.history[0]["id"], "restore")
    assert len(names(horses.root / "old")) == 5


def test_single_better_file(horses):
    folder = horses.root / "Fresh Horses"
    release(folder, FIRST)
    release(folder, FIRST[1:2], prefix="hi ", rate=16000)
    (folder / "hi 01 That Ol' Wind.wav").rename(folder / "copy.wav")
    g = horses.detail(scan(horses))
    assert [a["count"] for a in g["copies"]] == [1, 5]
    assert g["replaceable"][0][1] == ["02 That Ol' Wind.wav"]


def test_identical_tags_in_one_folder(horses):
    folder = horses.root / "Fresh Horses"
    release(folder, FIRST)
    for path in list(folder.iterdir())[:3]:
        shutil.copy(path, path.with_stem(path.stem + " (1)"))
    g = horses.detail(scan(horses))
    assert [a["count"] for a in g["copies"]] == [5, 3]
    horses.act(g["id"], "quarantine")
    assert names(folder) == sorted(
        f"{i:02} {t}.wav" for i, (t, _) in enumerate(FIRST, 1)
    )


def test_not_versions(horses):
    # A repeated title within one release and an unrelated same-named album
    release(horses.root / "a", [("Interlude", 3), ("Song", 9), ("Interlude", 3)], "x")
    release(horses.root / "b", [("Other", 3), ("Else", 9)], "y")
    release(horses.root / "Live", [("Interlude", 3), ("Song", 9)], "z")
    horses.scan()
    horses.refresh()
    assert not horses.results


def test_restore_after_interrupted_file_move(horses):
    folder = horses.root / "Fresh Horses"
    release(folder, FIRST, "one", "a ")
    release(folder, SECOND, "two", "b ")
    before = names(folder)
    key = scan(horses)
    rename, calls = Path.rename, []

    def flaky(self, target):
        calls.append(self)
        if len(calls) == 3:
            raise OSError("disk")
        return rename(self, target)

    with patch.object(Path, "rename", flaky), pytest.raises(OSError):
        horses.act(key, "quarantine")
    assert len(names(folder)) == len(before) - 2
    horses.refresh()
    horses.act(horses.history[0]["id"], "restore")
    assert names(folder) == before


def test_versions_fingerprint_pairs_by_song(horses):
    release(horses.root / "old", FIRST, "one")
    release(horses.root / "new", SECOND, "two")
    key = scan(horses)
    with (
        patch("musicdup.library.shutil.which", return_value="fpcalc"),
        patch("musicdup.library.fingerprint", return_value=[1, 2, 3]),
    ):
        horses.act(key, "fingerprint")
    assert all(
        t["similarity"] == 100 for t in horses.detail(key)["copies"][1]["tracks"]
    )


def log_rows(lib):
    with (lib.log_dir / lib.report["log"]).open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def test_cleanup_logs_before_moving(horses):
    folder = horses.root / "Fresh Horses"
    release(folder, FIRST, "one", "a ")
    release(folder, SECOND, "two", "b ")
    scan(horses)
    move, seen = horses.move_files, []

    def spy(*args):
        log = next(horses.log_dir.glob("*.csv")).read_text(encoding="utf-8-sig")
        seen.append((log.count("planned"), len(names(folder))))
        move(*args)

    with patch.object(horses, "move_files", spy):
        horses.act("", "cleanup")
    assert seen == [(5, 11)]
    rows = log_rows(horses)
    assert {r["result"] for r in rows} == {"quarantined"}
    assert all("fewer tracks (5 vs 6)" in r["reason"] for r in rows)
    assert all((horses.root / r["kept_file"]).is_file() for r in rows)
    assert not any((horses.root / r["file"]).exists() for r in rows)
    horses.refresh()
    assert not horses.results and horses.logs == [horses.report["log"]]
    client = TestClient(create_app(horses))
    assert client.get("/log/" + horses.logs[0]).status_code == 200
    assert client.get("/log/index.sqlite").status_code == 404


def test_cleanup_prefers_quality_over_track_count(horses):
    release(horses.root / "long", SECOND, "one")
    release(horses.root / "good", FIRST, "two", rate=16000)
    scan(horses)
    horses.act("", "cleanup")
    assert len(names(horses.root / "good")) == 5
    assert names(horses.root / "long") == ["04 To Make You Feel My Love.wav"]
    assert horses.report["moved"] == 5 and horses.report["unique"] == 1
    rows = log_rows(horses)
    assert [r["file"] for r in rows if r["result"] == "left in place"] == [
        str(Path("long/04 To Make You Feel My Love.wav"))
    ]
    assert "average quality is lower" in rows[0]["reason"]


def test_same_release_prefers_quality(horses):
    release(horses.root / "long", FIRST, "one")
    release(horses.root / "good", FIRST[:4], "one", rate=16000)
    scan(horses)
    horses.act("", "cleanup")
    assert names(horses.root / "long") == ["05 Ireland.wav"]
    assert len(names(horses.root / "good")) == 4


def test_cleanup_repeats_for_album_in_parts(horses):
    # Unrecognized part folders each replace some songs of the full copy
    release(horses.root / "full", SECOND, "one")
    release(horses.root / "Part A", SECOND[:3], "two", rate=16000)
    release(horses.root / "Part B", SECOND[3:], "two", rate=16000)
    scan(horses)
    horses.act("", "cleanup")
    assert names(horses.root / "full") == []
    assert horses.report["moved"] == 6 and horses.report["unique"] == 0
    assert all((horses.root / r["kept_file"]).is_file() for r in log_rows(horses))


def test_vinyl_discs_inside_other_version(horses):
    folder = horses.root / "The Clash/London Calling (1979)"
    release(folder, SECOND, "one")
    release(folder / "12 Vinyl 01", SECOND[:3], "two", rate=16000)
    release(folder / "12 Vinyl 02", SECOND[3:], "two", rate=16000)
    g = horses.detail(scan(horses))
    assert len(horses.results) == 1
    assert [(a["count"], a["complete"]) for a in g["copies"]] == [(6, True)] * 2
    assert g["copies"][0]["tracks"][-1]["disc"] == 2
    horses.act("", "cleanup")
    assert len(names(folder)) == 6
    assert len(names(folder / "12 Vinyl 01")) == 3
    horses.refresh()
    assert not horses.results
    horses.act(horses.history[0]["id"], "restore")
    assert len(names(folder)) == 12


def test_disc_folder_names():
    from musicdup.catalog import DISC

    for name, disc in {
        "CD1": 1,
        "Disc 2": 2,
        "12 Vinyl 01": 1,
        '12" Vinyl 02': 2,
        "Vinyl 3": 3,
        "Digital Media 02": 2,
        "Hybrid SACD 01": 1,
        "CD-R 1": 1,
        "DVD-Video 02": 2,
    }.items():
        assert int(DISC.fullmatch(name)[1]) == disc
    for name in ("LP5", "1979", "12 Songs", "Vinyl", "Live 1", "12 CD"):
        assert not DISC.fullmatch(name)


def test_cleanup_follows_chain_and_keeps_unique_songs(horses):
    # b loses to a, which has the same release; a then loses to the longer version
    release(horses.root / "a", FIRST + [("Bonus", 30)], "one")
    shutil.copytree(horses.root / "a", horses.root / "b")
    release(horses.root / "c", SECOND + [("Extra", 40)], "two")
    scan(horses)
    assert len(horses.results) == 2
    horses.act("", "cleanup")
    assert not (horses.root / "b").exists()
    assert names(horses.root / "a") == ["06 Bonus.wav"]
    assert len(names(horses.root / "c")) == 7
    for r in log_rows(horses):
        if r["result"] == "quarantined":
            assert (horses.root / r["kept_file"]).is_file()


def test_cleanup_skips_changed_folder_and_needs_log(horses):
    release(horses.root / "old", FIRST, "one")
    release(horses.root / "new", SECOND, "two")
    scan(horses)
    with patch.object(horses, "write_log", side_effect=OSError("full")):
        with pytest.raises(OSError):
            horses.act("", "cleanup")
    assert (horses.root / "old").exists()
    (horses.root / "old/new.txt").write_text("changed")
    horses.act("", "cleanup")
    assert "Scan again" in log_rows(horses)[0]["reason"]
    assert horses.report["moved"] == 0 and (horses.root / "old").exists()
