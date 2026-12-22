import io
import re
import unicodedata
from collections import defaultdict
from pathlib import Path

import mutagen
from PIL import Image

AUDIO = set("flac mp3 m4a mp4 ogg opus oga wav aiff aif ape wv wma mpc".split())
EXTRA = set("log cue pdf txt jpg jpeg png webp m3u m3u8 nfo sfv md5".split())
DISC = re.compile(r"(?:cd|disc|disk)[ _.-]*(\d+)", re.I)
FIELDS = ("artist", "album", "mb", "catalog", "year", "label", "discs", "edition")


def norm(value):
    return " ".join(unicodedata.normalize("NFC", str(value)).casefold().split())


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


def summarize(folder, files):
    tracks = [f["track"] for f in files.values() if "track" in f]
    good = [t for t in tracks if "error" not in t]
    if not good:
        return None
    a = {
        "path": folder,
        "count": len(tracks),
        "size": sum(f["size"] for f in files.values()),
    }
    for field in FIELDS:
        values = {norm(t[field]): t[field] for t in good if t[field]}
        if len(values) > 1:
            return None
        a[field] = next(iter(values.values()), "")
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
        if not t["n"] or not t["title"] or key in a["positions"]:
            return None
        a["positions"][key] = (norm(t["title"]), t["sec"], norm(t["performer"]))
        if t["total"] and totals.setdefault(t["disc"], t["total"]) != t["total"]:
            return None
    a["totals"] = totals
    discs = {t["disc"] for t in good}
    a["complete"] = len(discs) == (a["discs"] or max(discs)) and all(
        (nums := sorted(t["n"] for t in good if t["disc"] == d))
        == list(range(1, len(nums) + 1))
        and totals.get(d, len(nums)) == len(nums)
        for d in discs
    )
    lossless = all(
        t["codec"].lower() in {"flac", "alac", "wave", "aiff", "monkeysaudio"}
        for t in good
    )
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


def match(a, b):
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
            buckets[norm(a["artist"]), norm(a["album"])].append(a)
    for candidates in buckets.values():
        sets = []
        for a in sorted(candidates, key=lambda a: a["rank"], reverse=True):
            for group in sets:
                if all(match(a, b) for b in group):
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
