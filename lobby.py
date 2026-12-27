"""Choosing movies from a phone: the library, votes, the schedule and
starting playback, plus the format badges shown under a poster."""
import io
import json
import logging
import os
import re
import secrets
import threading
import time
import unicodedata
from collections import OrderedDict

import requests
from PIL import Image

log = logging.getLogger("uvicorn.error")
MOVIE, GROUPS = 1, (2, 6)  # library entry types; groups are scraped and user-made collections


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temp, path)


def read_json(path, fallback):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, type(fallback)) else fallback
    except FileNotFoundError:
        return fallback
    except (OSError, ValueError) as e:
        log.warning("Ignoring %s: %s", path, e)
        return fallback


# --- Format badges ---
def word(pattern):
    return re.compile(rf"(?<![a-z0-9])(?:{pattern})(?![a-z0-9])", re.I)


NAMED = {
    "4K": word(r"2160p|4k|uhd"),
    "Dolby Vision": word(r"dolby[ ._-]?vision|dovi|dv"),
    "HDR10+": re.compile(r"(?<![a-z0-9])hdr10(?:\+|plus)", re.I),
    "HDR": word(r"hdr(?:10)?"),
    "Atmos": word(r"atmos"),
    "DTS:X": word(r"dts[ ._:-]?x"),
    "3D": word(r"3d|h?sbs|h?ou"),
}


def find_formats(record, video=None):
    """Badges for a movie, from the Zidoo's own flags, its file names and, while
    it plays, the picture width and sound track. The HDMI output is not used: the
    player may upscale or convert, so it says nothing about the movie."""
    outer = record.get("aggregation") if isinstance(record.get("aggregation"), dict) else {}
    files = record.get("aggregations") or outer.get("aggregations") or []
    files = [f for f in files if isinstance(f, dict)]
    playing = str((video or {}).get("path") or "").rstrip("/").rsplit("/", 1)[-1]
    own = [f for f in files if playing and f.get("name") == playing]
    files = own or files  # of several versions, the one that is playing
    flagged = lambda flag: any(x.get(flag) is True for x in (files if own else (record, outer, *files)))
    names = []
    for f in files:
        inner = f.get("aggregation") if isinstance(f.get("aggregation"), dict) else {}
        names += [str(x.get(k) or "").rstrip("/").rsplit("/", 1)[-1] for x in (f, inner) for k in ("name", "uri")]
    sound = ""
    wide = False
    if video:
        names += [str(video.get(k) or "").rstrip("/").rsplit("/", 1)[-1] for k in ("title", "path")]
        names += [str(video.get(k) or "") for k in ("formt", "format")]
        audio = video.get("audio")
        sound = f"{audio.get('information') if isinstance(audio, dict) else ''} {video.get('audioInfo') or ''}"
        wide = isinstance(video.get("width"), (int, float)) and video["width"] >= 3000
    text = " | ".join(names)
    has = lambda name: bool(NAMED[name].search(text))
    badges = []
    if flagged("is4k") or wide or has("4K"):
        badges.append("4K")
    hdr = next((n for n in ("Dolby Vision", "HDR10+", "HDR") if has(n)), "HDR" if flagged("isHdr") else "")
    if hdr:
        badges.append(hdr)
    if flagged("is3d"):
        badges.append("3D")
    audio = next((n for n in ("Atmos", "DTS:X") if NAMED[n].search(f"{text} | {sound}")), "")
    if audio:
        badges.append(audio)
    return badges


# --- Which movie is this? ---
EXTENSION = re.compile(r"\.(?:mkv|mp4|m4v|iso|m2ts|ts|avi|mov|wmv|webm|bdmv|mpls|ifo|vob)$", re.I)
RELEASE_WORDS = word(r"2160p|1080[pi]|720p|480p|4k|uhd|blu[ -]?ray|bd ?rip|br ?rip|remux|web(?: ?dl| ?rip)?|hdtv|dvd(?: ?rip)?"
                     r"|hdr\d*|dovi|x26[45]|h ?26[45]|hevc|avc|imax|extended|unrated|remastered|directors? cut|complete")
DISC_FOLDERS = {"", "bdmv", "stream", "playlist", "video_ts", "index", "movieobject"}


def plain(name):
    """A name reduced to its letters and digits, for comparing."""
    text = unicodedata.normalize("NFKD", str(name)).replace("&", " and ").casefold()
    return "".join(c for c in text if c.isalnum())


def from_file_name(name):
    """("Night Ferry", "2025") from "Night.Ferry.2025.2160p.HDR.mkv"."""
    text = re.sub(r"\[[^\]]*\]", " ", EXTENSION.sub("", name.strip()))
    text = re.sub(r"[._]+", " ", text)
    year = ""
    years = [m for m in re.finditer(r"(?<!\d)(?:19|20)\d\d(?!\d)", text) if m.start() > 0]
    if years:
        year, text = years[-1][0], text[:years[-1].start()]
    if tag := RELEASE_WORDS.search(text, 1):
        text = text[:tag.start()]
    return re.sub(r"\s+", " ", text).strip(" -([{"), year


def guesses(video):
    """What the playing video may be called: (name, year) pairs, likeliest first.
    The Zidoo reports a library title or a file name, depending on how it was started."""
    title = str(video.get("title") or "").strip()
    parts = [p for p in re.split(r"[/\\]", str(video.get("path") or "")) if p]
    found = [(title, "")] if title and EXTENSION.sub("", title).casefold() not in DISC_FOLDERS else []
    for name in [title, *reversed(parts[-4:])]:
        if EXTENSION.sub("", name).casefold() in DISC_FOLDERS:
            continue
        guess = from_file_name(name)
        if len(plain(guess[0])) > 1 or guess[1]:
            found.append(guess)
    return list(dict.fromkeys(g for g in found if g[0]))[:5]


def best_match(rows, name, year):
    """The id of the movie with this very name, preferring the right year."""
    same = [r for r in rows if not r["group"] and plain(r["name"]) == plain(name)]
    if year:
        same = [r for r in same if r["year"] == year] or [r for r in same if not r["year"]] or same
    return same[0]["id"] if same else None


def close_names(a, b):
    """How alike two names are if one starts with all the words of the other, else 0."""
    a, b = sorted((re.findall(r"\w+", str(x).casefold()) for x in (a, b)), key=len)
    return len("".join(a)) / len("".join(b)) if a and a == b[:len(a)] else 0


TAGS = re.compile(r"(2160p|1080[pi]|720p|480p|576p|4k|uhd|bluray|blu|bdrip|brrip|bdremux|remux|web|webrip|webdl|hdtv|"
                  r"dvdrip|dvd|hdrip|hybrid|proper|repack|remastered|x264|x265|h264|h265|hevc|xvid|cam|hdcam|telesync)$")


def words(text):
    text = unicodedata.normalize("NFKD", str(text)).replace("'", "").replace("\u2019", "").lower()
    return re.findall(r"[a-z0-9]+", text)


def fit(file_name, title, year):
    """How well a file's name fits a movie. The driver for Control4 has the same rules."""
    want = [w for w in words(title) if w not in ("the", "a", "an", "and")]
    name = words(re.sub(r"\.\w{2,4}$", "", str(file_name)))
    years = [w for w in name[1:] if re.fullmatch(r"(19|20)\d\d", w) and w not in want]
    end = next((i for i, w in enumerate(name) if i and (w in years or TAGS.match(w))), len(name))
    head = name[:end]  # the title as the file has it
    score = 100 * sum(w in head for w in want) / len(want) if want else 0
    score -= min(15, 3 * sum(w not in want and w not in ("the", "a", "an", "and", "marvels") for w in head))
    if years and str(year).isdigit() and int(year):
        score += 40 if any(abs(int(y) - int(year)) <= 1 for y in years) else -40
    if {"2160p", "4k", "uhd"} & set(name):
        score += 20
    elif {"1080p", "1080i"} & set(name):
        score += 10
    elif "720p" in name:
        score += 5
    return score - (15 if {"cam", "hdcam", "telesync"} & set(name) else 0)


def own_file(movie_id, rows, title="", year=""):
    """The playable id of the movie's own file. The Zidoo can hold several for one
    movie, in an order that changes, and other movies it took for this one: the name
    decides. None if no file is this movie's."""
    files = [r for r in rows if isinstance(r, dict) and r.get("type") == 0 and (r.get("aggregationId") or 0) > 0]
    own = [f for f in files if f.get("parentId") == movie_id]
    if not own and len(files) == 1 and files[0].get("parentId") in (None, -1, 0):
        own = files
    if not own:
        return None
    best = min(own, key=lambda f: (-fit(f.get("name"), title, year), f["aggregationId"]))
    if len(own) > 1:
        log.info("%s has %d files; playing %s", title, len(own), best.get("name"))
    return best["aggregationId"]


# --- Library ---
class Library:
    """Lists and small posters are kept on disk, so that phones can also browse
    while the player is asleep."""
    KEEP = 600               # seconds
    THUMB_KEEP = 30 * 86400

    def __init__(self, zidoo, folder):
        self.zidoo = zidoo
        self.folder = folder
        self.lock = threading.Lock()        # for the posters
        self.list_lock = threading.Lock()   # for the lists; may be held while the player answers
        self.thumb_gate = threading.Semaphore(4)  # go easy on the player
        self.reset()

    def reset(self):
        self.lists, self.thumbs = {}, OrderedDict()  # name -> (rows, until)

    def forget(self):
        """For a different player: its ids mean other movies."""
        self.reset()
        for f in (*self.folder.glob("list-*.json"), *self.folder.glob("thumbs/*.jpg")):
            f.unlink(missing_ok=True)

    def listed(self, name, ask):
        """Library entries from the player, or the last ones it gave if it is asleep."""
        return self.kept(name, lambda: self.tidy(ask()))

    def kept(self, name, ask):
        with self.list_lock:
            return self._kept(name, ask)

    def _kept(self, name, ask):
        rows, until = self.lists.get(name, ([], 0.0))
        if time.monotonic() < until:
            return rows
        path = self.folder / f"list-{name}.json"
        try:
            fresh = ask()
        except (requests.RequestException, ValueError):
            rows = rows or read_json(path, [])
            if not rows:
                raise
            return rows
        if fresh != rows:
            try:
                write_json(path, fresh)
            except OSError as e:
                log.warning("Could not keep the movie list: %s", e)
        self.lists[name] = (fresh, time.monotonic() + self.KEEP)
        return fresh

    @staticmethod
    def tidy(rows):
        out = []
        for r in rows:
            inner = r.get("aggregation") if isinstance(r.get("aggregation"), dict) else {}
            if r.get("id") is None or r.get("type") not in (MOVIE, *GROUPS):
                continue
            year = re.search(r"(?:19|20)\d\d", str(r.get("year") or inner.get("year") or r.get("releaseDate")
                                                 or inner.get("releaseDate") or ""))
            out.append({"id": r["id"], "name": str(r.get("name") or inner.get("title") or inner.get("name") or ""),
                        "group": r["type"] in GROUPS, "year": year[0] if year else ""})
        return out

    def all(self):
        """Every movie and collection, in the Zidoo's own order."""
        return self.listed("all", lambda: self.zidoo.listing(12, 10000) or self.zidoo.listing(0, 10000))

    def newest(self):
        return self.listed("newest", lambda: self.zidoo.listing(9, 60))

    # What the Zidoo's filter calls these, and the two that are lists of their own.
    SHOWS = {"4k": 0, "3d": 1, "bluray": 2, "unwatched": 4}
    LISTS = {"favorites": 1, "kids": 8}

    def filters(self):
        """The genres and the person's own categories, for the phone page."""
        def ask():
            genres = {}
            for g in self.zidoo.genres():  # the Zidoo can hold one name twice
                genres.setdefault(g["name"], []).append(g["id"])
            try:
                albums = self.zidoo.albums()
            except (requests.RequestException, ValueError):
                albums = []
            return [{"genres": [{"name": n, "ids": sorted(i)} for n, i in sorted(genres.items())], "albums": albums}]
        return self.kept("choices", ask)[0]

    def filtered(self, genre="", show="", album=0, decade=0):
        """Movies and collections that meet every filter given; decade 1 is before 1950.
        LookupError if a filter is unknown."""
        known = self.filters() if genre or album else {"genres": [], "albums": []}
        ids = next((g["ids"] for g in known["genres"] if g["name"] == genre), None)
        if genre and ids is None or show and show not in {**self.SHOWS, **self.LISTS} \
                or album and album not in [a["id"] for a in known["albums"]]:
            raise LookupError("There is no such filter any more. Reload the page.")
        lists = []
        if genre or show in self.SHOWS:
            kind = self.SHOWS.get(show, -1)
            lists.append([m for i in ids or [-1]
                          for m in self.listed(f"genre-{i}-{kind}", lambda i=i: self.zidoo.filter(i, kind))])
        if show in self.LISTS:
            lists.append(self.listed(f"show-{show}", lambda: self.zidoo.listing(self.LISTS[show], 5000)))
        if album:
            lists.append(self.listed(f"album-{int(album)}", lambda: self.zidoo.album(album)))
        found = {m["id"]: m for m in (lists.pop(0) if lists else self.all())}
        for rows in lists:
            also = {m["id"] for m in rows}
            found = {i: m for i, m in found.items() if i in also}
        out = self.from_decade(found.values(), decade) if decade else found.values()
        return sorted(out, key=lambda m: re.sub(r"^(the|an?) ", "", m["name"].casefold()))

    def from_decade(self, rows, decade):
        """Movies of that decade, and collections with one in it. A collection's own year is
        that of its latest movie, so only later ones have to be opened to know."""
        first, last = (0, 1949) if decade == 1 else (decade, decade + 9)
        out, asleep = [], False
        for m in rows:
            years = [int(m["year"] or 0)]
            if m["group"] and not 0 < years[0] <= last and not asleep:
                try:
                    years += [int(x["year"] or 0) for x in
                              self.kept(f"inside-{int(m['id'])}", lambda i=m["id"]: self.inside(i))]
                except (requests.RequestException, ValueError):
                    asleep = True  # do not wait for every other collection too
            if any(y and first <= y <= last for y in years):
                out.append(m)
        return out

    def search(self, text):
        return self.tidy(self.zidoo.search(text))

    def inside(self, group_id):
        return [m for m in self.tidy(self.zidoo.rows_in(group_id)) if not m["group"]]

    def thumb(self, entry_id):
        with self.lock:
            if entry_id in self.thumbs:
                self.thumbs.move_to_end(entry_id)
                return self.thumbs[entry_id]
        path = self.folder / "thumbs" / f"{entry_id}.jpg"
        data = path.read_bytes() if path.is_file() else None
        if data is None or time.time() - path.stat().st_mtime > self.THUMB_KEEP:
            try:
                data = self.fetch_thumb(entry_id) or data
            except requests.RequestException:
                if data is None:
                    raise
            else:
                if data is None:
                    return None
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                except OSError as e:
                    log.warning("Could not keep a poster: %s", e)
        with self.lock:
            self.thumbs[entry_id] = data
            while len(self.thumbs) > 800:
                self.thumbs.popitem(last=False)
        return data

    def fetch_thumb(self, entry_id):
        with self.thumb_gate:
            raw = self.zidoo.poster(entry_id, 240, 360)
        if raw is None:
            return None
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        img.thumbnail((240, 360))
        out = io.BytesIO()
        img.save(out, "JPEG", quality=80)
        return out.getvalue()


# --- Playback ---
class Control4:
    """The Zidoo Movies driver for Control4, when it listens for this service. It
    turns the room on, selects the Zidoo and starts the movie."""

    def __init__(self, cfg):
        self.cfg = cfg

    @property
    def on(self):
        return bool(self.cfg.control4_on and self.cfg.control4_host)

    def ask(self, path, **params):
        """Raises Refused with something to tell the person."""
        try:
            r = requests.get(f"http://{self.cfg.control4_host}{path}", params=params, timeout=8,
                             headers={"X-Poster-Key": self.cfg.control4_key})
            answer = r.json()
        except (requests.RequestException, ValueError) as e:
            log.warning("Control4 did not answer: %s", type(e).__name__)
            raise Refused("Control4 is not answering.")
        if not r.ok:
            raise Refused("Control4 refused: " + str(answer.get("error") or r.status_code))
        return answer

    def works(self):
        """None if the driver answers properly, else what is wrong."""
        try:
            self.ask("/ping")
        except Refused as e:
            return str(e)


class Refused(Exception):
    """Control4 could not start the movie; the message says why."""


class Busy(Exception):
    """Another movie is playing; its title is the message."""


class Player:
    """Starts movies the way the Control4 driver does. The Zidoo can hang if it is
    asked again while its player is starting, so a request is sent exactly once."""
    STOP_WAIT = 3
    GUARD = 8
    SAME_GUARD = 20

    def __init__(self, zidoo, control4):
        self.zidoo = zidoo
        self.control4 = control4
        self.lock = threading.Lock()
        self.last_id, self.last_at = None, -1000.0

    def play(self, movie_id, name, replace=False):
        """Raises Busy, Refused, ValueError (nothing to play) or RequestException."""
        with self.lock:
            since = time.monotonic() - self.last_at
            if since < self.GUARD or (movie_id == self.last_id and since < self.SAME_GUARD):
                return "ignored"  # the previous request is still starting up
            try:
                video = self.zidoo.now_playing()
            except (requests.RequestException, ValueError):
                if not self.control4.on:
                    raise
                video = None  # asleep: Control4 wakes it
            active = video and video.get("status") in (1, 2)
            if active and not replace:
                raise Busy(video.get("title") or "A movie")
            if self.control4.on:
                self.control4.ask("/play", id=movie_id, title=name)  # it also stops the other movie
                self.last_id, self.last_at = movie_id, time.monotonic()
                return "asked"
            movie = self.zidoo.entry(movie_id)
            file_id = own_file(movie_id, self.zidoo.rows(movie), movie.get("name") or name, movie.get("year"))
            if not file_id:
                raise ValueError("The Zidoo did not say which file belongs to this movie.")
            if active:
                self.zidoo.key("Key.MediaStop")
                time.sleep(self.STOP_WAIT)
            self.last_id, self.last_at = movie_id, time.monotonic()
            try:
                self.zidoo.start(file_id)
            except requests.Timeout:
                pass  # it has the request; never send it twice
            return "started"


# --- Votes ---
class Votes:
    EACH = 5  # per phone

    def __init__(self, folder):
        self.path = folder / "votes.json"
        self.lock = threading.Lock()
        self.movies = read_json(self.path, {})  # id -> {"name", "voters"}

    def toggle(self, movie_id, name, voter):
        """True if the phone now votes for the movie. ValueError past the limit."""
        with self.lock:
            key = str(movie_id)
            voters = self.movies.get(key, {}).get("voters", [])
            if voter in voters:
                voters.remove(voter)
                if not voters:
                    self.movies.pop(key)
                now = False
            else:
                if sum(voter in m["voters"] for m in self.movies.values()) >= self.EACH:
                    raise ValueError(f"You can vote for up to {self.EACH} movies. Take one vote back first.")
                if len(self.movies) >= 300 and key not in self.movies:
                    raise ValueError("The vote list is full.")
                self.movies.setdefault(key, {"name": name, "voters": []})["voters"].append(voter)
                now = True
            write_json(self.path, self.movies)
            return now

    def clear(self):
        with self.lock:
            self.movies = {}
            write_json(self.path, self.movies)

    def result(self, voter):
        with self.lock:
            rows = [{"id": int(k), "name": m["name"], "votes": len(m["voters"]), "mine": voter in m["voters"]}
                    for k, m in self.movies.items()]
        return sorted(rows, key=lambda r: (-r["votes"], r["name"]))


# --- Schedule ---
class Schedule:
    """Showings people have planned. The one whose day it is takes over the poster screen."""
    STAYS = 30 * 60       # seconds a showing stays after its start time
    AHEAD = 180 * 86400   # how far ahead one may be planned
    ANNOUNCE = 14 * 86400  # how far ahead its poster is shown
    MOST = 100

    def __init__(self, folder, takeover=lambda: "day"):
        self.takeover = takeover  # "day", or how many hours before its start a showing takes over
        self.path = folder / "schedule.json"
        self.lock = threading.RLock()  # used by the phones and by the poller
        self.list = read_json(self.path, [])  # {"key", "id", "name", "at", "from", "minutes"}, soonest first
        old = folder / "feature.json"  # what an earlier version kept: one movie, up at once
        if not self.path.is_file() and old.is_file():
            was = read_json(old, {})
            if was.get("at"):
                self.list = [{"key": secrets.token_hex(4), **was, "from": 0, "minutes": 0}]

    def _keep(self, showings):
        showings = sorted(showings, key=lambda s: s["at"])
        write_json(self.path, showings)
        self.list = showings

    def all(self):
        """Every showing that has not passed."""
        with self.lock:
            left = [s for s in self.list if time.time() <= s["at"] + self.STAYS]
            if len(left) < len(self.list):
                self._keep(left)
            return left

    def _takes_over(self, showing):
        hours = self.takeover()
        return showing["from"] if hours == "day" else max(showing["from"], showing["at"] - int(hours) * 3600)

    def current(self):
        """The showing that has the screen, the first one if there are more, or None."""
        return next((s for s in self.all() if self._takes_over(s) <= time.time()), None)

    def coming(self):
        """Showings that do not have the screen yet, near enough to announce."""
        now = time.time()
        return [s for s in self.all() if now < self._takes_over(s) and s["at"] < now + self.ANNOUNCE]

    def put(self, movie_id, name, at, day, minutes=0, key=""):
        """Plan a showing, or move the one with this key. The day is when it begins where
        the phone is: this server may well run on another clock."""
        now = time.time()
        if not now - 60 < at < now + self.AHEAD:
            raise ValueError("Pick a time in the next 6 months." if at > now else "That time has passed.")
        if not 0 <= at - day <= 25 * 3600:
            raise ValueError("Unusable day")
        with self.lock:
            others = self.all()
            if key and not any(s["key"] == key for s in others):
                raise ValueError("That showing was cancelled or has passed.")
            others = [s for s in others if s["key"] != key and (s["id"], s["at"]) != (movie_id, int(at))]
            if len(others) >= self.MOST:
                raise ValueError("The schedule is full. Cancel a showing first.")
            new = {"key": key or secrets.token_hex(4), "id": movie_id, "name": name, "at": int(at),
                   "from": int(min(day, at - 6 * 3600)),  # just past midnight still counts as that evening
                   "minutes": min(600, max(0, int(minutes)))}
            self._keep(others + [new])
            return new

    def cancel(self, key):
        with self.lock:
            self._keep([s for s in self.all() if s["key"] != key])

    def begun(self, movie_id):
        """A movie is playing. True if that was a planned showing, which is then done."""
        with self.lock:
            due = next((s for s in self.all() if s["id"] == movie_id and time.time() > s["at"] - 3600), None)
            if due:
                self.cancel(due["key"])
            return bool(due)


# --- PIN ---
class Gate:
    """Checks the PIN for starting movies. Five wrong tries lock it for a minute."""

    def __init__(self):
        self.wrong, self.locked_until = 0, 0.0

    def check(self, given, pin):
        """None if fine, else what to tell the person."""
        if not pin:
            return None
        if time.monotonic() < self.locked_until:
            return "Too many wrong PINs. Wait a minute."
        if str(given or "") == pin:
            self.wrong = 0
            return None
        if given:
            self.wrong += 1
            if self.wrong >= 5:
                self.wrong, self.locked_until = 0, time.monotonic() + 60
            return "Wrong PIN."
        return "Enter the PIN."
