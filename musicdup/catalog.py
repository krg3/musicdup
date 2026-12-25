import io
import re
import unicodedata
from collections import defaultdict
from pathlib import Path

import mutagen
from PIL import Image

AUDIO = set("flac mp3 m4a mp4 ogg opus oga wav aiff aif ape wv wma mpc".split())
EXTRA = set("log cue pdf txt jpg jpeg png webp m3u m3u8 nfo sfv md5".split())
# Disc folders, including MusicBrainz medium names such as "12 Vinyl 01"
DISC = re.compile(
    r"""(?:(?:7|10|12)["\u201d\u2033]?[ _-]*(?:inch[ _-]*)?(?=vinyl))?
    (?:(?:hybrid|enhanced|shm|blu-spec|copy[ ]control)[ _-]+)?
    (?:cd(?:-?r)?|hdcd|sacd|disc|disk|digital[ _-]media|vinyl|cassette
    |dvd(?:-?(?:audio|video))?|blu-?ray)
    [ _.-]*(\d+)""",
    re.I | re.X,
)
LOSSLESS = {"flac", "alac", "wave", "aiff", "monkeysaudio"}
FEATURING = re.compile(r"[(\[](?:feat|ft|featuring)\b[^)\]]*[)\]]")
# Folder cues for a different recording or mix, not just another pressing
RECORDING = re.compile(r"remix|mono|stereo|live|compilation")
FIELDS = ("artist", "album", "mb", "catalog", "year", "label", "discs", "edition")


def norm(value):
    return " ".join(unicodedata.normalize("NFC", str(value)).casefold().split())


def loose(value):
    """Compare names without punctuation, so Ol' equals Ol\u2019."""
    text = FEATURING.sub("", unicodedata.normalize("NFKC", str(value)).casefold())
    text = text.replace("&", "and")
    return "".join(c for c in text if unicodedata.category(c)[0] not in "PSZC") or norm(
        value
    )


def number(value):
    match = re.search(r"\d+", str(value))
    return int(match[0]) if match else 0


def pixels(source):
    try:
        with Image.open(source) as im:
            return im.width * im.height
    except Exception:
        return 0


def read(path):
    try:
        audio = mutagen.File(path)
        info = audio.info
        tags = {norm(k): v for k, v in (audio.tags or {}).items()}

        def tag(*keys):
            for key in keys:
                value = tags.get(norm(key))
                if value:
                    if isinstance(value, list):
                        value = value[0]
                    if isinstance(value, tuple):
                        return "/".join(map(str, value))
                    if isinstance(value, bytes):
                        return value.decode(errors="replace")
                    return str(value).strip()
            return ""

        def custom(key):
            return tag(key, "TXXX:" + key, "----:com.apple.iTunes:" + key)

        pos = tag("tracknumber", "TRCK", "trkn", "WM/TrackNumber")
        disc = tag("discnumber", "TPOS", "disk", "WM/PartOfSet")
        codec = getattr(info, "codec", "") or type(audio).__name__
        if codec.startswith("mp4a"):
            codec = "AAC"
        art = [p.data for p in getattr(audio, "pictures", [])]
        art.extend(v.data for k, v in tags.items() if k.startswith("apic:"))
        art.extend(tags.get("covr", []))
        return dict(
            artist=tag("albumartist", "album artist", "TPE2", "aART", "WM/AlbumArtist")
            or tag("artist", "TPE1", "©ART", "Author"),
            performer=tag("artist", "TPE1", "©ART", "Author"),
            album=tag("album", "TALB", "©alb", "WM/AlbumTitle"),
            title=tag("title", "TIT2", "©nam"),
            mb=custom("MusicBrainz Album Id")
            or tag("musicbrainz_albumid", "MusicBrainz/Album Id"),
            catalog=custom("CATALOGNUMBER") or custom("CATALOG NUMBER"),
            year=tag("date", "TDRC", "©day", "WM/Year")[:4],
            label=custom("LABEL") or tag("TPUB", "organization", "publisher"),
            edition=custom("EDITION") or custom("MusicBrainz Album Comment"),
            disc=number(disc) or 1,
            discs=number(tag("disctotal", "totaldiscs") or disc.partition("/")[2]),
            n=number(pos),
            total=number(tag("tracktotal", "totaltracks") or pos.partition("/")[2]),
            sec=round(info.length, 2),
            codec=codec,
            rate=getattr(info, "sample_rate", 0),
            bits=getattr(info, "bits_per_sample", 0),
            kbps=round((getattr(info, "bitrate", 0) or 0) / 1000),
            tags=len(tags),
            art=max((pixels(io.BytesIO(x)) for x in art), default=0),
        )
    except Exception as exc:
        return {"error": str(exc) or "Unreadable"}


def suffix(path):
    return Path(path).suffix.lower()[1:]


def quality(t):
    lossless = t["codec"].lower() in LOSSLESS
    return lossless, t["bits"] * t["rate"] if lossless else t["kbps"]


def grade(a):
    """Coarse sound quality, so near-equal lossy bitrates count as the same."""
    lossless, value = a["rank"][3:5]
    return lossless, value if lossless else round(value / 32)


def version_rank(a):
    """Between versions, sound quality comes before the number of tracks."""
    rank = a["rank"]
    return [rank[2], *grade(a), *rank[:2], *rank[4:]]


def why(best, other, versions=False):
    """Explain the first ranking measure that put one copy behind another."""
    x, y = best["rank"], other["rank"]
    unit = 1 / 1000 if x[3] else 1
    kbps = "kbps per channel, uncompressed" if x[3] else "kbps"
    reasons = [
        "it has gaps or missing tracks",
        f"it has fewer tracks ({y[1]} vs {x[1]})",
        f"it has more unreadable or failed tracks ({-y[2]} vs {-x[2]})",
        "it is not fully lossless",
        f"its average quality is lower ({y[4] * unit:.0f} vs {x[4] * unit:.0f} {kbps})",
        "it mixes more formats",
        "its files have fewer tags",
        "its artwork is smaller",
        "it has fewer logs, cue sheets or booklets",
    ]
    if versions:
        x, y = version_rank(best), version_rank(other)
        reasons = [reasons[i] for i in (2, 3, 4, 0, 1, 4, 5, 6, 7, 8)]
    for reason, a, b in zip(reasons, x, y):
        if a != b:
            return reason
    return "it ties on every measure, so the first one found is kept"


def better(source, keep, pairs):
    """Whether the files to be replaced clearly sound better than the kept ones."""
    old = [quality(source[n]["track"]) for n in pairs]
    new = [quality(keep[n]["track"]) for n in pairs.values()]
    if sum(q[0] for q in old) != sum(q[0] for q in new):
        return sum(q[0] for q in old) > sum(q[0] for q in new)
    # Average bitrates of equivalent variable-bitrate files differ slightly.
    slack = 0.05 * sum(q[1] for q in new) if all(q[0] for q in new) else 32 * len(new)
    return sum(q[1] for q in old) > sum(q[1] for q in new) + slack


def songs(files):
    return {
        name: (
            loose(t["title"]),
            t["sec"],
            loose(t["performer"]) if t["performer"] else "",
            (t["disc"], t["n"]),
        )
        for name, f in files.items()
        if (t := f.get("track")) and "error" not in t and t["title"]
    }


def same_song(a, b):
    return (
        a[0] == b[0]
        and abs(a[1] - b[1]) <= 10
        and (not a[2] or not b[2] or a[2] in b[2] or b[2] in a[2])
    )


def counterparts(source, keep):
    """Pair each source file with its own kept file holding the same song."""
    titles = defaultdict(list)
    for name, song in keep.items():
        titles[song[0]].append(name)
    options = sorted(
        (song[3] != keep[other][3], abs(song[1] - keep[other][1]), name, other)
        for name, song in source.items()
        for other in titles[song[0]]
        if same_song(song, keep[other])
    )
    pairs, used = {}, set()
    for _, _, name, other in options:
        if name not in pairs and other not in used:
            pairs[name] = other
            used.add(other)
    return pairs


def split(files):
    """Separate the versions of one album that share a folder."""
    names = songs(files)

    def track(name):
        return files[name]["track"]

    def source(name):
        t = track(name)
        return t["mb"], t["year"], t["codec"], t["rate"], t["bits"]

    def repeated(a, b):
        # One release can repeat a title, such as an interlude, at another position.
        return same_song(names[a], names[b]) and (
            names[a][3] == names[b][3] or source(a) != source(b)
        )

    def clean(part):
        titles = defaultdict(list)
        for name in part:
            if any(repeated(name, other) for other in titles[names[name][0]]):
                return False
            titles[names[name][0]].append(name)
        return True

    if clean(names):
        return [list(names)]
    for fields in (
        ["mb"],
        ["codec"],
        ["year", "label", "catalog", "edition", "total", "discs"],
        ["codec", "rate", "bits"],
    ):
        parts = defaultdict(list)
        for name in names:
            parts[tuple(norm(track(name)[k]) for k in fields)].append(name)
        if all(clean(part) for part in parts.values()):
            return list(parts.values())
    # Nothing tells the versions apart, so collect the best file of each song first.
    parts = []
    for name in sorted(
        names, key=lambda n: (*(-int(v) for v in quality(track(n))), len(n), n)
    ):
        for part in parts:
            if not any(repeated(name, other) for other in part):
                part.append(name)
                break
        else:
            parts.append([name])
    return parts


def versions(folder, files):
    """Return the album copies in a folder, usually one that owns every file."""
    if a := summarize(folder, files):
        return [a]
    albums = defaultdict(dict)
    for name in songs(files):
        t = files[name]["track"]
        if t["artist"] and t["album"]:
            albums[loose(t["artist"]), loose(t["album"])][name] = files[name]
    parts = [part for album in albums.values() for part in split(album)]
    audio = sum("track" in f for f in files.values())
    if len(parts) == 1 and len(parts[0]) == audio:
        return [summarize(folder, files, strict=False)]
    return [
        summarize(folder, {n: files[n] for n in part}, strict=False)
        | {"files": sorted(part)}
        for part in parts
    ]


def summarize(folder, files, strict=True):
    tracks = [f["track"] for f in files.values() if "track" in f]
    good = [t for t in tracks if "error" not in t]
    if not good:
        return None
    a = {
        "path": folder,
        "count": len(tracks),
        "size": sum(f["size"] for f in files.values()),
        "files": None,
        "strict": strict,
        "songs": songs(files),
    }
    for field in FIELDS:
        values = {norm(t[field]): t[field] for t in good if t[field]}
        if len(values) > 1 and strict:
            return None
        # Loose artist and album values differ only in punctuation.
        a[field] = (
            next(iter(values.values()), "")
            if len(values) == 1 or field in ("artist", "album")
            else ""
        )
    if not a["artist"] or not a["album"]:
        return None
    # Preserve edition cues even when tags omit them.
    a["hints"] = sorted(
        re.findall(
            r"\b(?:remaster(?:ed)?|remix(?:ed)?|deluxe|expanded|anniversary|mono|stereo|special edition|live|compilation)\b",
            norm(folder).replace("_", " "),
        )
    )
    a["bad"] = sum("error" in t or t.get("verified") is False for t in tracks)
    a["verified"] = all(t.get("verified") for t in tracks)
    a["art"] = max([t["art"] for t in good] + [f.get("art", 0) for f in files.values()])
    a["extras"] = sum(suffix(name) in {"log", "cue", "pdf"} for name in files)
    a["format"] = ", ".join(sorted({t["codec"] for t in good}))
    a["seconds"] = round(sum(t["sec"] for t in good))
    a["positions"] = {}
    totals = {}
    for t in good:
        key = f"{t['disc']}.{t['n']}"
        if strict and (not t["n"] or not t["title"] or key in a["positions"]):
            return None
        a["positions"][key] = (norm(t["title"]), t["sec"], norm(t["performer"]))
        if (
            t["total"]
            and totals.setdefault(t["disc"], t["total"]) != t["total"]
            and strict
        ):
            return None
    a["totals"] = totals
    discs = {t["disc"] for t in good}
    a["complete"] = len(discs) == (a["discs"] or max(discs)) and all(
        (nums := sorted(t["n"] for t in good if t["disc"] == d))
        == list(range(1, len(nums) + 1))
        and totals.get(d, len(nums)) == len(nums)
        for d in discs
    )
    lossless = all(quality(t)[0] for t in good)
    a["rank"] = [
        int(a["complete"]),
        len(good),
        -a["bad"],
        int(lossless),
        sum(t["bits"] * t["rate"] if lossless else t["kbps"] for t in good) / len(good),
        -len({(t["codec"], t["rate"], t["bits"]) for t in good}),
        sum(t["tags"] for t in good) / len(good),
        a["art"],
        a["extras"],
    ]
    return a


def match_versions(a, b):
    if any(
        set(filter(RECORDING.match, a["hints"]))
        ^ set(filter(RECORDING.match, b["hints"]))
    ):
        return False
    shared = len(counterparts(a["songs"], b["songs"]))
    if a["path"] == b["path"]:
        return shared > 0
    return shared >= max(2, 0.6 * min(len(a["songs"]), len(b["songs"])))


def match(a, b):
    if not a["strict"] or not b["strict"]:
        return False
    if a["hints"] != b["hints"]:
        return False
    if any(a[k] and b[k] and norm(a[k]) != norm(b[k]) for k in FIELDS):
        return False
    if any(b["totals"].get(k, v) != v for k, v in a["totals"].items()):
        return False
    x, y = a["positions"], b["positions"]
    if len(x) > len(y):
        x, y = y, x
    if len(x) < len(y) and (len(x) < 2 or len(x) < 0.6 * len(y)):
        return False
    for k, (title, sec, artist) in x.items():
        if k not in y:
            return False
        other, duration, performer = y[k]
        if (
            title != other
            or abs(sec - duration) > 3
            or (artist and performer and artist != performer)
        ):
            return False
    return abs(sum(v[1] - y[k][1] for k, v in x.items())) <= max(5, len(x))


def groups(albums):
    buckets = defaultdict(list)
    for a in albums:
        if a:
            buckets[loose(a["artist"]), loose(a["album"])].append(a)
    for candidates in buckets.values():
        sets = []
        for a in sorted(candidates, key=lambda a: a["rank"], reverse=True):
            for group in sets:
                # A shorter copy that sounds better competes as another version.
                if grade(a) <= grade(group[0]) and all(match(a, b) for b in group):
                    group.append(a)
                    break
            else:
                sets.append([a])
        for group in sets:
            if len(group) > 1:
                incomplete = any(
                    not a["complete"]
                    or a["positions"].keys() != group[0]["positions"].keys()
                    for a in group
                )
                high = not incomplete and all(a["mb"] and not a["bad"] for a in group)
                yield (
                    group,
                    "Incomplete" if incomplete else "High" if high else "Review",
                )
        # The best copy of each release then competes with the other releases.
        rivals = []
        for best in sorted((s[0] for s in sets), key=version_rank, reverse=True):
            for group in rivals:
                if match_versions(group[0], best):
                    group.append(best)
                    break
            else:
                rivals.append([best])
        for group in rivals:
            if len(group) > 1:
                yield group, "Versions"
