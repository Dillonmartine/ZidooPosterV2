"""Zidoo movie poster display.

One background task polls the Zidoo. Browsers are told about a change only when
something on screen actually changes, and posters are resized here so a slow
display (a Raspberry Pi) never has to scale an image.
"""
import asyncio
import colorsys
import hashlib
import html
import io
import json
import logging
import os
import re
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import requests
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps

import segno

from lobby import (Busy, Control4, Gate, Library, Player, Refused, Schedule, Votes, best_match, close_names, find_formats,
                   guesses, plain)
from settings import Settings

log = logging.getLogger("uvicorn.error")
BASE = Path(__file__).resolve().parent

# --- Configuration ---


DATA = Path(os.getenv("DATA_DIR") or BASE / "data")  # settings and the last poster
CONFIG_PASSWORD = os.getenv("CONFIG_PASSWORD", "").strip().strip("'\"")
cfg = Settings(DATA)

STATUS_POLL = 5           # seconds between status checks
TRAILER_POLL = 2          # seconds between status checks during a trailer
TRAILER_MAX = 900         # seconds any trailer may play
TRAILER_LOADING = 60      # seconds allowed on top for loading and buffering
HTTP_TIMEOUT = 8          # seconds
HEARTBEAT = 10            # seconds between checks that the Zidoo is alive
HEARTBEAT_TIMEOUT = 4     # seconds it has to answer
OFFLINE_AFTER = 2         # missed checks in a row before it counts as offline
PING_INTERVAL = 10        # seconds between keep-alives to the browsers
FROZEN_AFTER = 200        # seconds without a word from a page, which says something every 30
DEFAULT_ACCENT = "#e8c26a"

# --- Page ---
# Your own logo file for the Rotten Tomatoes score; without one a ticket icon is shown.
SCORE_LOGO = next((f"score-logo.{e}" for e in ("svg", "png", "webp")
                   if (BASE / "static" / f"score-logo.{e}").is_file()), "")
PAGE = (BASE / "templates" / "index.html").read_text(encoding="utf-8")
TRAILERS_PAGE = (BASE / "templates" / "trailers.html").read_text(encoding="utf-8")
MOVIES_PAGE = (BASE / "templates" / "movies.html").read_text(encoding="utf-8")
CONFIG_PAGE = (BASE / "templates" / "config.html").read_text(encoding="utf-8")


def build():
    """Changes with the page or its settings; open displays then reload themselves."""
    parts = (PAGE, cfg.theater_name, cfg.display_style, cfg.display_rotate, cfg.trailer_size,
             cfg.trailer_sound, cfg.show_qr, cfg.qr_address, SCORE_LOGO)
    return hashlib.sha1("\0".join(map(str, parts)).encode()).hexdigest()[:10]


def display_page():
    fields = {"BUILD": build(), "STYLE": cfg.display_style, "ROTATE": cfg.display_rotate, "TRAILER_SIZE": cfg.trailer_size,
              "SCORE_LOGO": SCORE_LOGO, "SHOW_QR": "on" if cfg.show_qr else "off", "TRAILER_SOUND": "on" if cfg.trailer_sound else "off",
              "THEATER_NAME": html.escape(cfg.theater_name)}
    return re.sub(r"\{\{(\w+)\}\}", lambda m: fields[m[1]], PAGE)


# --- Zidoo client ---


class Zidoo:
    def __init__(self):
        self.http = requests.Session()

    @property
    def base(self):
        return f"http://{cfg.zidoo_host}"

    def _get(self, path, **params):
        r = self.http.get(self.base + path, params=params, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        return r

    def is_alive(self):
        """True if the Zidoo answers its API properly, not just the network."""
        try:
            # Own request: the shared session belongs to the poller's thread.
            r = requests.get(self.base + "/VideoPlay/getPlayStatus", timeout=HEARTBEAT_TIMEOUT)
            r.raise_for_status()
            return isinstance(r.json(), dict)
        except (requests.RequestException, ValueError):
            return False

    def now_playing(self):
        """The playing video as a dict, or None when nothing is playing."""
        data = self._get("/VideoPlay/getPlayStatus").json()
        return data.get("video") if data.get("status") == 200 else None

    def find_movie(self, video):
        """The library's movie for a playing video, or None. Raises if the Zidoo
        is too busy to say, as it can be while a movie starts."""
        for name, year in guesses(video):
            hits = Library.tidy(self.search(name))
            if found := best_match(hits, name, year):
                return found
            # The Zidoo's own best hit, if it is at least a close one.
            top = next((h for h in hits if not h["group"]), None)
            alike = close_names(top["name"], name) if top else 0
            if alike > 0.85:
                return top["id"]
            if alike and year:  # "Star Wars" 1977 for "Star Wars: Episode IV" of that year
                released = str(movie_info(self.details(top["id"])).get("releaseDate") or "")
                if released[:4] == year:
                    return top["id"]
        return None

    def recent(self):
        """The newest library entries: movies, but also whole collections."""
        data = self._get("/Poster/v2/getAggregations", type=9, start=0, count=cfg.recent_count).json()
        rows = self.rows(data)
        if not rows:  # its library can stop while the rest of it still answers
            status = data.get("status") if isinstance(data, dict) else None
            raise ValueError(f"no movies in its answer (status {status})")
        return rows

    @staticmethod
    def rows(data):
        """The list in an answer, under whichever name this firmware uses."""
        if not isinstance(data, dict):
            return []
        found = next((data[k] for k in ("array", "data", "list", "aggregations") if isinstance(data.get(k), list) and data[k]), [])
        return [r for r in found if isinstance(r, dict)]

    def listing(self, kind, count):
        """Library entries: kind 9 is recently added, 12 all movies, 0 everything."""
        return self.rows(self._get("/Poster/v2/getAggregations", type=kind, start=0, count=count).json())

    def search(self, text):
        data = self._get("/Poster/v2/searchAggregation", q=text, type=0, start=0, count=60).json()
        if data.get("status") not in (None, 200):
            raise ValueError(f"The Zidoo is busy (status {data.get('status')})")
        hits = [h for k in ("all", "movies", "collections") for h in (data.get(k) or [])] + self.rows(data)
        rows = [h["aggregation"] if isinstance(h.get("aggregation"), dict) and "id" in h["aggregation"] else h
                for h in hits if isinstance(h, dict)]
        return list({r.get("id"): r for r in rows}.values())

    def genres(self):
        """[{"id", "name"}] from wherever this firmware puts them in its answer."""
        found = []

        def look(node, key=""):
            if isinstance(node, str) and node[:1] in ("[", "{"):  # a list sent as text
                try:
                    node = json.loads(node)
                except ValueError:
                    return
            if isinstance(node, dict):
                for k, v in node.items():
                    look(v, k)
            elif isinstance(node, list) and "genre" in key.lower():
                found.extend(g for g in node if isinstance(g, dict))
            elif isinstance(node, list):
                for v in node:
                    look(v)
        look(self.checked("/ZidooPoster/getFilters"))
        genres = [{"id": int(g["id"]), "name": str(g.get("name") or "").strip()} for g in found
                  if str(g.get("id", "")).isdigit() and g.get("name")]
        return list({g["id"]: g for g in genres}.values())

    def filter(self, genre=-1, video=-1):
        """Movies and collections by genre id and video type (0 4K, 1 3D, 2 Blu-ray, 4 unwatched).
        Never add type=1: the Zidoo then ignores the other filters and lists everything."""
        return self.rows(self.checked("/ZidooPoster/filter", source=-1, videoType=video, genre=genre,
                                      year="", sort=0, page=1, count=10000))

    def albums(self):
        """The person's own categories."""
        rows = self.rows(self.checked("/Poster/v2/getAlbums", start=0, count=200))
        return [{"id": r["id"], "name": str(r["name"])} for r in rows if isinstance(r.get("id"), int) and r.get("name")]

    def album(self, album_id):
        return self.rows(self.checked("/Poster/v2/getAlbumAggregations", albumId=album_id, start=0, count=5000))

    def checked(self, path, **params):
        """An answer that is known to be one: a busy player says so with a status."""
        for wait in (1, 2, 0):
            data = self._get(path, **params).json()
            if not isinstance(data, dict) or data.get("status") in (None, 200):
                return data
            time.sleep(wait)
        raise ValueError(f"The Zidoo is busy (status {data['status']})")

    def rows_in(self, entry_id):
        """What a movie or collection holds: files (type 0) and movies (type 1)."""
        return self.rows(self.entry(entry_id))

    def entry(self, entry_id):
        """A movie or collection with its name, its year and what it holds."""
        return self._get("/ZidooPoster/getCollection", id=entry_id).json()

    def start(self, file_id):
        self._get("/ZidooPoster/PlayVideo", id=file_id, type=-1)

    def key(self, name):
        self._get("/ZidooControlCenter/RemoteControl/sendkey", key=name)

    def members(self, collection_id):
        """Ids of the movies in a collection (its list also holds their files)."""
        return [r["id"] for r in self.rows_in(collection_id) if r.get("type") == 1]

    def details(self, movie_id):
        """The movie's full record; its basic facts are in aggregation.aggregation."""
        return self._get("/Poster/v2/getDetail", id=movie_id).json()

    def trailers(self, movie_id):
        """YouTube ids of the movie's trailers, best first."""
        reply = self._get("/Poster/v2/getTrailerList", aggregationId=movie_id)
        try:
            data = reply.json()
        except ValueError:  # an empty answer: no trailers
            return []
        if isinstance(data, dict):  # an error, or the list inside a wrapper
            data = next((v for v in data.values() if isinstance(v, list)), [])
        return rank_trailers([e for e in data or [] if isinstance(e, dict)])

    def poster(self, movie_id, width=1000, height=1500):
        """Poster bytes, or None if the Zidoo answers with something else."""
        raw = self._get("/Poster/v2/getPoster", id=movie_id, w=width, h=height).content
        try:
            Image.open(io.BytesIO(raw)).verify()
            return raw
        except Exception:
            return None


# --- Rotten Tomatoes ---


class RottenTomatoes:
    """Critics' scores by way of OMDb, whose free key allows 1,000 lookups a day."""
    URL = "https://www.omdbapi.com/"
    KEEP, RETRY = 24 * 3600, 600  # seconds to keep an answer, or wait after a failure

    def __init__(self):
        self.reset()

    def reset(self):
        self.known = {}  # lookup -> (score, valid until)
        self.blocked_until = 0.0

    def key_works(self):
        """True or False, or None if OMDb could not be asked."""
        try:
            r = requests.get(self.URL, params={"i": "tt0111161", "apikey": cfg.omdb_api_key},
                             timeout=HTTP_TIMEOUT)
            return True if r.ok else False if r.status_code == 401 else None
        except requests.RequestException:
            return None

    def score(self, info):
        """"87%", or "" if there is none."""
        if not cfg.omdb_api_key:
            return ""
        imdb = str(info.get("imdbId") or "")
        title = info.get("title") or info.get("name")
        if re.fullmatch(r"tt\d+", imdb):
            query = {"i": imdb}
        elif title:
            query = {"t": title, "y": str(info.get("releaseDate") or "")[:4], "type": "movie"}
        else:
            return ""
        lookup, now = tuple(query.values()), time.monotonic()
        score, until = self.known.get(lookup, ("", 0.0))
        if now < until or now < self.blocked_until:
            return score
        try:
            r = requests.get(self.URL, params={**query, "apikey": cfg.omdb_api_key}, timeout=HTTP_TIMEOUT)
            if not r.ok:
                raise RuntimeError(f"OMDb answered {r.status_code}"
                                   + (" (wrong key or daily limit)" if r.status_code == 401 else ""))
            ratings = r.json().get("Ratings") or []
        except (requests.RequestException, ValueError, RuntimeError) as e:
            # Never log a request error itself: its text contains the key.
            log.warning("No Rotten Tomatoes score: %s",
                        e if isinstance(e, RuntimeError) else type(e).__name__)
            self.blocked_until = now + self.RETRY
            return score
        score = next((x.get("Value", "") for x in ratings if x.get("Source") == "Rotten Tomatoes"), "")
        score = score if re.fullmatch(r"\d{1,3}%", score) else ""
        self.known[lookup] = (score, now + self.KEEP)
        return score


tomatoes = RottenTomatoes()


# --- Posters ---
PLACEHOLDER = (BASE / "static" / "placeholder.jpg").read_bytes()
posters = {}  # key -> original bytes, newest last


def store_poster(movie_id, raw):
    key = f"{movie_id}-{hashlib.sha1(raw).hexdigest()[:10]}"
    posters.pop(key, None)
    posters[key] = raw
    while len(posters) > 4:
        posters.pop(next(iter(posters)))
    return key


@lru_cache(maxsize=12)
def render_poster(key, width, height):
    """The poster at exactly the size the display will show it."""
    img = Image.open(io.BytesIO(posters[key]))
    img.draft("RGB", (width, height))
    img = img.convert("RGB")
    ratio = (img.width / img.height) / (width / height)
    if 0.92 < ratio < 1.08:  # close to the frame: trim the sliver
        img = ImageOps.fit(img, (width, height), Image.Resampling.LANCZOS)
    else:                    # odd shape: keep all of it, on black
        img = ImageOps.pad(img, (width, height), Image.Resampling.LANCZOS, color="black")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=88)
    return out.getvalue()


def accent_colour(raw):
    """The poster's strongest colour, lifted so it reads on black."""
    img = Image.open(io.BytesIO(raw))
    img.draft("RGB", (100, 150))
    img = img.convert("RGB").resize((40, 60)).quantize(16).convert("RGB")
    best, best_score = None, 0
    for count, rgb in img.getcolors(2400):
        h, l, s = colorsys.rgb_to_hls(*(c / 255 for c in rgb))
        score = count ** 0.5 * s * (1 - abs(2 * l - 1))
        if s > 0.2 and score > best_score:
            best, best_score = (h, s), score
    if not best:
        return DEFAULT_ACCENT
    h, s = best
    s = min(max(s, 0.45), 0.85)
    l = 0.6
    while True:
        r, g, b = colorsys.hls_to_rgb(h, l, s)
        if 0.2126 * r ** 2.2 + 0.7152 * g ** 2.2 + 0.0722 * b ** 2.2 > 0.3 or l > 0.9:
            return "#%02x%02x%02x" % tuple(round(c * 255) for c in (r, g, b))
        l += 0.03


# --- Text ---


def format_runtime(value):
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return ""
    if minutes <= 0:
        return ""
    h, m = divmod(minutes, 60)
    return " ".join(p for p in (f"{h}h" if h else "", f"{m}m" if m else "") if p)


def format_score(value):
    """A review score out of 10, or nothing if the movie has no votes."""
    try:
        score = float(value)
    except (TypeError, ValueError):
        return ""
    return f"{score:.1f}" if 0 < score <= 10 else ""


def format_release(value):
    try:
        d = datetime.strptime(str(value)[:10], "%Y-%m-%d")
        return f"{d:%b} {d.day}, {d.year}"
    except ValueError:
        return str(value or "")


def to_seconds(milliseconds):
    return float(milliseconds or 0) / 1000


# --- Trailers ---
VIDEO_ID = re.compile(r"[\w-]{11}")


def rank_trailers(entries):
    """YouTube ids from the Zidoo's trailer list, best first."""
    ranked = []
    for e in entries:
        key, kind = str(e.get("key") or ""), str(e.get("type") or "").lower()
        if str(e.get("site") or "").lower() != "youtube" or not VIDEO_ID.fullmatch(key):
            continue
        if kind in ("clip", "featurette", "behind the scenes", "bloopers"):
            continue
        size = e.get("size") if isinstance(e.get("size"), int) else 0
        ranked.append(((kind == "trailer", kind == "teaser", e.get("language") == "en", size), key))
    ranked.sort(key=lambda t: t[0], reverse=True)
    return list(dict.fromkeys(key for _, key in ranked))


RATINGS = {"G": 0, "TV-Y": 0, "TV-G": 0, "PG": 1, "TV-Y7": 1, "TV-PG": 1, "PG-13": 2, "TV-14": 2,
           "R": 3, "NC-17": 4, "X": 4, "TV-MA": 4}


def rating_level(value):
    """How strict an age rating is, 0 (G) to 4 (NC-17). None if there is none
    or it is not a US rating, whose names mean different things elsewhere."""
    return RATINGS.get(str(value or "").strip().upper())


def rating_allowed(value, limit):
    """Whether an age rating is within a limit from the settings. Unrated movies
    are not, once there is a limit."""
    if limit == "any":
        return True
    level = rating_level(value)
    return level is not None and level <= RATINGS[limit.upper()]


def trailer_allowed(value):
    """A trailer brings the movie's poster up with it, so both limits count."""
    return rating_allowed(value, cfg.trailer_rating) and rating_allowed(value, cfg.poster_rating)


def movie_date(record, by):
    """When a movie was released ("release") or added to the library ("added"),
    as something that sorts; None if the Zidoo does not say."""
    if by == "release":
        date = str(movie_info(record).get("releaseDate") or "")[:10]
        return date if re.fullmatch(r"\d{4}-\d\d-\d\d", date) else None
    files = record.get("aggregations") or (record.get("aggregation") or {}).get("aggregations") or []
    added = [(f.get("aggregation") or {}).get("addedTime") for f in files if isinstance(f, dict)]
    return max((a for a in added if isinstance(a, int) and a > 0), default=None)


def movie_info(record):
    """The movie's facts within a getDetail answer."""
    outer = record.get("aggregation") or {}
    return outer.get("aggregation") or outer


# --- What is on screen ---


class Display:
    """Current state. poll() is only ever called by the single poller task."""

    def __init__(self, zidoo):
        self.zidoo = zidoo
        self.movie_id = None
        self.entry_id = None        # its library entry: a collection, or the movie itself
        self.names = {}             # entry id -> name
        self.groups = set()         # entries that are collections
        self.latest = {}            # (collection, settings) -> (movie id, when to ask again)
        self.card = {"poster": None, "accent": DEFAULT_ACCENT, "title": "",
                     "rating": "", "score": "", "score_from": "",
                     "runtime": "", "release": "", "formats": []}
        self.record = {}            # the Zidoo's record of that movie
        self.next_poster = 0.0      # when the idle poster may change
        self.eager_until = 0.0      # check often until then: a movie is starting
        self.playing_title = None   # last video title looked up
        self.playing_id = None      # and the movie it matched
        self.look_again = 0.0       # when to retry a lookup that found nothing
        self.look_wait = 0
        self.expected = None        # {"id", "until", "not"}: a movie asked for from a phone
        self.no_art = 0             # movies in a row without a poster
        self.incomplete = False     # whether the Zidoo was too busy to give all of the card
        self.refill_at, self.refill_wait = 0.0, 4
        self.unsure = False         # whether the name on the Zidoo still has to be looked up
        self.last_report = 0.0      # when the Zidoo last reported a video
        self.reports = deque(maxlen=30)  # its different answers, for /playing
        self.video = {}             # what the Zidoo last said, for /playing
        self.playing = False
        self.paused = False
        self.position = self.duration = 0.0
        self.polled_at = time.monotonic()
        self.offline = False        # set by the heartbeat
        self.library_down = False   # it answers the heartbeat, but gives no movies or posters
        self.failing_since = None   # when that began
        self.trailer = None         # {"token", "youtube", "limit"} while one runs
        self.trailer_ends = 0.0
        self.trailers = {}          # movie id -> (YouTube ids, when to ask again)
        self.ratings = {}           # movie id -> (age rating, when to ask again)
        self.unplayable = set()     # YouTube ids that may not be embedded
        self.last_trailer_id = None
        self.posters_shown = 0      # since the last trailer
        self.trailer_from = time.monotonic()  # when the wait for the next trailer began
        self.since_coming = 0       # posters since the last one of a planned showing
        self.announced = {}         # showing -> when its poster was last up
        self.counted = False        # whether what is playing was matched to a showing
        self.seen = {}              # movie id -> when shown, in the current cycle
        self.last_shown = {}        # movie id -> when, also from earlier cycles
        self.seen_art = {}          # the same by artwork, to catch double entries
        self.load()

    def load(self):
        """Start from the poster saved by an earlier run, if there is one."""
        try:
            saved = json.loads((DATA / "last.json").read_text(encoding="utf-8"))
            if not rating_allowed(saved["card"].get("rating"), cfg.poster_rating):
                return
            raw = (DATA / "last.jpg").read_bytes()
            key = store_poster(saved["movie_id"], raw)
            self.card = {**self.card, **saved["card"], "poster": key}
            self.movie_id = self.entry_id = saved["movie_id"]
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("Ignoring saved poster: %s", e)

    def save(self):
        """Called when the Zidoo goes offline and at shutdown, to spare the disk."""
        raw = posters.get(self.card["poster"])
        if not raw:
            return
        try:
            DATA.mkdir(parents=True, exist_ok=True)
            (DATA / "last.jpg").write_bytes(raw)
            (DATA / "last.json").write_text(
                json.dumps({"movie_id": self.movie_id, "card": self.card}), encoding="utf-8")
        except OSError as e:
            log.warning("Could not save poster: %s", e)

    def poll(self):
        try:
            video = self.zidoo.now_playing()
            self.video = video or {}
            self.note(video)
            expected = self.expected
            if not video and expected:
                expected["not"] = None  # the movie before it has stopped
            if not video and self.between():
                return  # still loading: leave the movie up
            if not video:
                self.playing_title = self.playing_id = None  # the next movie is looked up afresh
        except Exception as e:
            # Keep everything as it is; the heartbeat decides what is offline.
            log.warning("Status request failed: %s", e)
            return
        try:
            if video:
                self.trailer_from = time.monotonic()  # the wait begins when it is over
            if video and self.show_playing(video):
                self.trailer = None  # a movie always wins
                self.next_poster = 0.0
                return
            self.playing = False
            now = time.monotonic()
            if video:  # playing something outside the movie library: posters only
                self.trailer = None
                self.posters_shown = 0
            if self.trailer:
                if now < self.trailer_ends:
                    return
                self.trailer = None
                self.next_poster, self.trailer_from = 0.0, now
            tonight = schedule.current()
            if tonight and self.movie_id != tonight["id"]:
                self.show_movie(tonight["id"], tonight["name"], required=True)
                self.posters_shown, self.next_poster = 1, now + cfg.refresh_time
                return
            if now + 0.25 < self.next_poster:
                return
            self.next_poster = now + cfg.refresh_time
            if cfg.trailer_every and not self.library_down and self.posters_shown \
                    and now - self.trailer_from >= cfg.trailer_every * 60:
                if self.start_trailer(tonight):
                    self.posters_shown, self.trailer_from = 0, now  # moved on again when it ends
                    return
            if not tonight:
                if cfg.coming_every and self.since_coming >= cfg.coming_every and self.show_coming():
                    self.since_coming = 0
                else:
                    self.show_recent()
                    self.since_coming += 1
            self.posters_shown += 1
            self.library_works()
        except Exception as e:
            self.library_fails(e)

    LIBRARY_PATIENCE = 20  # seconds without a poster before the screen says so

    def library_works(self):
        if self.library_down:
            log.info("The Zidoo's library answers again")
        self.library_down, self.failing_since = False, None

    def library_fails(self, why):
        """No new poster. Logged once, then said on screen if it goes on."""
        now = time.monotonic()
        if self.failing_since is None:
            self.failing_since = now
            log.warning("Could not update poster: %s", why)
        elif not self.library_down and now - self.failing_since >= self.LIBRARY_PATIENCE:
            self.library_down = True
            log.warning("The Zidoo answers, but its library does not: %s. Keeping the last poster; "
                        "opening Home Theater on the Zidoo or restarting it may help", why)

    def note(self, video):
        """Keep the Zidoo's different answers, to see afterwards what it did."""
        said = {k: v for k, v in video.items() if k != "currentPosition"} if video else None
        if not self.reports or self.reports[-1]["zidoo"] != said:
            self.reports.append({"at": int(time.time()), "zidoo": said})

    def between(self):
        """Whether a playing movie is only gone for a moment, as while it loads."""
        return self.playing and time.monotonic() - self.last_report < 15

    def expect(self, movie_id):
        """A phone asks for this movie. Through Control4 it can take a minute to begin."""
        self.eager_until = time.monotonic() + 180
        self.expected = {"id": movie_id, "until": time.monotonic() + 300, "not": self.playing_title}

    def show_playing(self, video):
        """The Zidoo says what is playing by name only, and can change that name while a
        movie loads. So a movie stays up until playback stops, unless the name turns out
        to be another movie of the library."""
        title = f"{video.get('title') or ''}|{video.get('path') or ''}"
        now = self.last_report = time.monotonic()
        if self.expected and now > self.expected["until"]:
            self.expected = None
        if self.expected and title != self.expected["not"]:
            self.playing_id, self.expected = self.expected["id"], None  # asked for from a phone
            self.playing_title, self.unsure, self.counted = title, False, False
        elif title != self.playing_title:
            self.playing_title, self.unsure = title, True
            self.look_again, self.look_wait = 0.0, 0
        if self.unsure and now >= self.look_again:
            # Found nothing, or the Zidoo was busy: ask again, less and less often.
            self.look_wait = min(60, self.look_wait * 2 or 4)
            self.look_again = now + self.look_wait
            try:
                found = self.zidoo.find_movie(video)
            except (requests.RequestException, ValueError):
                self.look_again, self.look_wait = now + 3, 0  # busy, not absent
                if self.playing_id is None:
                    raise
                found = None
            if found:
                self.unsure = False
                # The same name again, as a remake has, is no reason to doubt what is up.
                up = plain(self.card["title"]) if self.playing_id == self.movie_id else ""
                if found != self.playing_id and not (up and any(plain(n) == up for n, _ in guesses(video))):
                    self.playing_id, self.counted = found, False
            elif self.playing_id is None:
                log.info("Playing %r, which is not in the movie library; see /playing", video.get("title"))
        if self.playing_id is None:
            return False  # not in the movie library
        new_movie = self.playing_id != self.movie_id
        if new_movie:
            self.refill_wait, self.refill_at = 4, time.monotonic() + 4
            self.show_movie(self.playing_id, video.get("title") or "", required=True)
        elif self.incomplete and time.monotonic() >= self.refill_at:
            # The Zidoo was busy when the movie began: fill in what is missing.
            self.refill_wait = min(60, self.refill_wait * 1.5)
            self.refill_at = time.monotonic() + self.refill_wait
            self.show_movie(self.playing_id, self.card["title"], required=True)

        length = to_seconds(video.get("duration"))
        intro = 0 < length < 300  # a cinema intro: no end time or badges from that
        position = to_seconds(video.get("currentPosition"))
        now = time.monotonic()
        if self.playing and not new_movie:
            moved, elapsed = position - self.position, now - self.polled_at
            if elapsed < 1:
                return True  # too soon to tell playing from paused
            self.paused = video.get("status") == 2 or abs(moved) < elapsed * 0.25
        else:
            self.paused = False
        formats = self.card["formats"] if intro else find_formats(self.record, video)
        if formats != self.card["formats"]:
            self.card = {**self.card, "formats": formats}
        if not self.counted:  # once per start: a later showing of the same movie stays
            self.counted = schedule.begun(self.playing_id)
        self.duration = 0.0 if intro else length
        self.position, self.polled_at, self.playing = position, now, True
        return True

    def forget_old(self):
        """Drop posters shown longer than the history setting ago from the history."""
        limit = time.monotonic() - cfg.poster_history * 60
        self.seen = {k: t for k, t in self.seen.items() if t > limit}
        self.seen_art = {k: t for k, t in self.seen_art.items() if t > limit}

    def recent_ids(self):
        rows = self.zidoo.recent()
        self.names = {r["id"]: r.get("name") or "" for r in rows}
        self.groups = {r["id"] for r in rows if r.get("type") in (2, 6)}  # scraped, user-made
        return list(self.names)

    def movie_for(self, entry_id):
        """The movie to show for a library entry. For a collection that is its
        latest movie within the age limit, unless the settings ask for the
        collection's own poster."""
        if entry_id not in self.groups or cfg.collections == "poster":
            return entry_id
        by, limit = cfg.collections, cfg.poster_rating
        movie_id, until = self.latest.get((entry_id, by, limit), (None, 0.0))
        if time.monotonic() < until:
            return movie_id
        dated = []
        for member in self.zidoo.members(entry_id):
            try:
                record = self.zidoo.details(member)
                date = movie_date(record, by)
            except Exception as e:
                log.warning("No details for %s: %s", member, e)
                continue
            if date and rating_allowed(movie_info(record).get("certification"), limit):
                dated.append((date, member))
        movie_id = max(dated)[1] if dated else entry_id  # nothing to go by: as it was
        self.latest[entry_id, by, limit] = (movie_id, time.monotonic() + 3600)
        return movie_id

    def unseen(self, ids):
        """Movies not in the history, shuffled, in two halves: those not shown for
        longest, and the rest. Drawing from the first half first means a poster
        that ended one cycle cannot open the next."""
        left = [i for i in ids if i not in self.seen and i not in (self.movie_id, self.entry_id)]
        secrets.SystemRandom().shuffle(left)
        left.sort(key=lambda i: self.last_shown.get(i, 0.0))
        half = (len(left) + 1) // 2
        first, rest = left[:half], left[half:]
        secrets.SystemRandom().shuffle(first)
        return first, rest

    def show_recent(self):
        """Show a random recent movie that is not in the history. Once all of
        them are, start a new cycle."""
        self.forget_old()
        ids = self.recent_ids()
        self.last_shown = {i: self.last_shown[i] for i in ids if i in self.last_shown}
        self.no_art = 0
        for _ in range(2):  # what is left of this cycle, else a new one
            first, rest = self.unseen(ids)
            for movie_id in first + rest:
                self.seen[movie_id] = self.last_shown[movie_id] = time.monotonic()
                if self.show_movie(movie_id):
                    return
                if self.no_art >= 8:  # not one movie without a poster, but no posters at all
                    raise ValueError("it gives no posters")
            self.seen, self.seen_art = {}, {}
        if self.no_art and self.no_art >= len(ids) - 1:
            raise ValueError("it gives no posters")
        if self.movie_id is not None and not rating_allowed(self.card["rating"], cfg.poster_rating):
            # Nothing else to show, but what is up (say, the movie that just
            # ended) is over the limit.
            self.card = {**dict.fromkeys(self.card, ""), "formats": [], "accent": DEFAULT_ACCENT,
                         "poster": store_poster("none", PLACEHOLDER), "title": "No movies within the age limit"}
            self.movie_id = self.entry_id = None

    def show_coming(self):
        """The poster of a movie planned for another day, the one not shown for longest.
        False if there is none, so the usual posters go on."""
        coming = schedule.coming()
        self.announced = {s["key"]: self.announced.get(s["key"], 0.0) for s in coming}
        for s in sorted(coming, key=lambda s: self.announced[s["key"]]):
            self.announced[s["key"]] = time.monotonic()
            try:
                if s["id"] != self.movie_id and self.show_movie(s["id"], s["name"], planned=True):
                    return True
            except (requests.RequestException, ValueError) as e:
                log.warning("No poster for the showing of %s: %s", s["name"], e)
        return False

    def trailer_for(self, movie_id):
        """The best playable YouTube id, or None."""
        found, until = self.trailers.get(movie_id, ([], 0.0))
        if not found and time.monotonic() > until:  # none: ask again in an hour
            try:
                found, wait = self.zidoo.trailers(movie_id), 3600
            except requests.RequestException as e:  # must not hold up the posters
                log.warning("No trailer list for %s: %s", movie_id, e)
                found, wait = [], 600
            self.trailers[movie_id] = (found, time.monotonic() + wait)
        return next((t for t in found if t not in self.unplayable), None)

    def suitable(self, movie_id, limit):
        """Whether a movie is within an age limit."""
        if limit == "any":
            return True
        rating, until = self.ratings.get(movie_id, ("", 0.0))
        if time.monotonic() > until:
            try:
                rating = movie_info(self.zidoo.details(movie_id)).get("certification")
            except (requests.RequestException, ValueError, AttributeError) as e:
                log.warning("No age rating for %s: %s", movie_id, e)
                return False
            self.ratings[movie_id] = (rating, time.monotonic() + 3600)
        return rating_allowed(rating, limit)

    def start_trailer(self, tonight=None):
        """Play a random recent movie's trailer. Its poster comes up with it, so
        only the movie on screen or ones this cycle has not shown will do. If none
        of those has a trailer, this is tried again after the next poster."""
        if tonight:  # only the showing's own
            trailer = self.trailer_for(self.movie_id)
            return bool(trailer and self.suitable(self.movie_id, cfg.trailer_rating)
                        and self.run_trailer(self.entry_id, trailer))
        self.forget_old()
        recent = self.recent_ids()
        ids = self.unseen(recent)[0] + [i for i in recent if i == self.entry_id]
        secrets.SystemRandom().shuffle(ids)
        ids.sort(key=lambda i: i == self.last_trailer_id)  # avoid an immediate repeat
        for movie_id in ids:
            shown = self.movie_for(movie_id)
            trailer = self.trailer_for(shown)
            if trailer and self.suitable(shown, cfg.trailer_rating) and self.suitable(shown, cfg.poster_rating) and (
                    movie_id == self.entry_id or self.show_movie(movie_id)):
                return self.run_trailer(movie_id, trailer)
        return False

    def run_trailer(self, entry_id, youtube):
        self.trailer = {"token": secrets.token_hex(4), "youtube": youtube,
                        "limit": cfg.trailer_limit or TRAILER_MAX}
        # The display stops it on time; this is for one that does not.
        self.trailer_ends = time.monotonic() + self.trailer["limit"] + TRAILER_LOADING
        self.last_trailer_id = entry_id
        return True

    def show_movie(self, movie_id, fallback_title="", required=False, planned=False):
        """Put a movie on screen. Unless required, skip it (and return False) if
        it is over the age limit, has no artwork, or the same artwork was already shown this cycle.
        A planned one is skipped only if it has no artwork."""
        entry_id, movie_id = movie_id, self.movie_for(movie_id)
        if not (required or planned) and not self.suitable(movie_id, cfg.poster_rating):
            return False
        raw = self.zidoo.poster(movie_id)
        art = hashlib.sha1(raw).hexdigest()[:10] if raw else None
        self.no_art = 0 if art else self.no_art + 1
        if not required:
            current = (self.card["poster"] or "").rsplit("-", 1)[-1]
            if art is None or not planned and (art in self.seen_art or art == current):
                return False
        raw = raw or PLACEHOLDER
        try:
            record = self.zidoo.details(movie_id)
            info = movie_info(record)
        except Exception as e:
            log.warning("No details for %s: %s", movie_id, e)
            record, info = {}, {}
        critics = tomatoes.score(info)
        # A busy Zidoo answers without details or artwork; show_playing asks again.
        self.incomplete = not info or not art
        kept = self.card if not art and movie_id == self.movie_id else {}
        self.card = {
            "poster": kept.get("poster") or store_poster(movie_id, raw),
            "accent": kept.get("accent") or accent_colour(raw),
            "title": info.get("title") or info.get("name") or fallback_title or self.names.get(entry_id, ""),
            "rating": str(info.get("certification") or ""),
            "score": critics or format_score(info.get("voteAverage")),
            "score_from": "rt" if critics else "",
            "runtime": format_runtime(info.get("runtime")),
            "release": format_release(info.get("releaseDate")),
            "formats": find_formats(record),
        }
        self.record = record
        self.movie_id, self.entry_id = movie_id, entry_id
        for i in (movie_id, entry_id):
            self.seen[i] = self.last_shown[i] = time.monotonic()
        if art:
            self.seen_art[art] = time.monotonic()
        return True

    def new_player(self):
        """Forget everything that belonged to the previous Zidoo address."""
        self.next_poster = 0.0
        self.movie_id = self.entry_id = self.playing_title = self.playing_id = self.last_trailer_id = None
        self.playing = False
        self.trailer = None
        self.trailers, self.ratings, self.latest = {}, {}, {}
        self.seen, self.seen_art, self.last_shown = {}, {}, {}

    def position_now(self):
        if self.paused:
            return self.position
        return min(self.position + time.monotonic() - self.polled_at, self.duration)

    def message(self):
        playing = self.playing and not self.offline
        tonight = None if playing else schedule.current()
        coming = None if playing or tonight or not cfg.coming_every else next(
            (s["at"] for s in schedule.coming() if s["id"] == self.movie_id), None)
        return {"type": "state", "build": build(), **self.card, "offline": self.offline or self.library_down and not playing,
                "feature": tonight["at"] if tonight and tonight["id"] == self.movie_id else None,
                "coming": coming,
                "trailer": None if playing or self.offline or self.library_down else self.trailer, "playing": playing, "paused": self.paused, "duration": self.duration,
                "position": self.position_now() if playing else 0}


    def pause(self):
        """Seconds until the next look at the Zidoo."""
        if self.trailer or time.monotonic() < self.eager_until:
            return TRAILER_POLL
        if self.playing:
            return STATUS_POLL
        return min(STATUS_POLL, max(0.5, self.next_poster - time.monotonic()))


schedule = Schedule(DATA, lambda: cfg.takeover)
display = Display(Zidoo())
library = Library(Zidoo(), DATA)  # its own connection: phones must not delay the screen
control4 = Control4(cfg)
player = Player(library.zidoo, control4)
votes = Votes(DATA)
gate = Gate()
clients = set()


closing = set()
alive = {}  # display -> when its page last said something


async def hang_up(ws):
    try:
        await asyncio.wait_for(ws.close(1011), 5)
    except Exception:
        pass


async def broadcast(message):
    text = json.dumps(message)
    for ws in list(clients):
        try:
            await asyncio.wait_for(ws.send_text(text), 5)
        except Exception:
            clients.discard(ws)
            log.info("A display stopped answering; %d left", len(clients))
            task = asyncio.create_task(hang_up(ws))  # so that it notices, and connects again
            closing.add(task)
            task.add_done_callback(closing.discard)


def needs_update(old, new, seconds_since):
    if old is None:
        return True
    timing = ("position",)
    if any(old[k] != new[k] for k in new if k not in timing):
        return True
    # Displays advance the bar themselves; correct them only after a seek.
    expected = old["position"] + (0 if old["paused"] else seconds_since)
    return new["playing"] and abs(expected - new["position"]) > 3


async def poller():
    sent, sent_at = None, 0.0
    while True:
        wake.clear()
        try:
            if clients:  # nobody watching: no need to change posters
                if not display.offline:
                    await asyncio.to_thread(display.poll)
                now, message = time.monotonic(), display.message()
                if message["trailer"] and (not sent or sent["trailer"] != message["trailer"]):
                    watching.clear()
                    watching.update(clients)
                if needs_update(sent, message, now - sent_at):
                    await broadcast(message)
                    sent, sent_at = message, now
        except Exception:
            log.exception("Poll failed")
        try:
            await asyncio.wait_for(wake.wait(), display.pause() if clients else None)
        except asyncio.TimeoutError:
            pass


async def zidoo_heartbeat():
    """Tracks whether the Zidoo is alive; the poller is woken on any change."""
    missed = 0
    while True:
        missed = 0 if await asyncio.to_thread(display.zidoo.is_alive) else missed + 1
        if missed == OFFLINE_AFTER:
            log.warning("Media player offline: no answer from %s", cfg.zidoo_host or "(no address set)")
            display.offline = True
            wake.set()
            await asyncio.to_thread(display.save)
        elif missed == 0 and display.offline:
            log.info("Media player back online")
            display.offline = False
            wake.set()
        await asyncio.sleep(HEARTBEAT)


async def browser_ping():
    """Lets displays notice a dead connection and reconnect."""
    while True:
        await asyncio.sleep(PING_INTERVAL)
        await broadcast({"type": "ping"})
        # A browser can keep the connection up while its page no longer runs.
        for ws, heard in list(alive.items()):
            if time.monotonic() - heard > FROZEN_AFTER:
                alive.pop(ws, None)
                log.warning("A display at %s is connected, but its page has frozen. Restart the browser on it",
                            ws.client.host if ws.client else "?")


def trailer_done(ws, report=None):
    """A display finished (or lost) the trailer; move on when all of them have."""
    trailer = display.trailer
    if not trailer or (report and report.get("token") != trailer["token"]):
        return
    if report and report.get("blocked"):
        log.info("Trailer %s for %r cannot be embedded; skipping it from now on",
                 trailer["youtube"], display.card["title"])
        display.unplayable.add(trailer["youtube"])
    if ws in watching:
        watching.discard(ws)
        if not watching:
            display.trailer = None
            display.next_poster = 0.0
            display.trailer_from = time.monotonic()  # posters get their full time
            wake.set()


def save_stats(ws, report):
    """Remember how smoothly each screen's last fade ran, for /stats."""
    screen = ws.client.host if ws.client else "unknown"
    stats.pop(screen, None)
    stats[screen] = {"at": f"{datetime.now():%H:%M:%S}",
                     **{k: str(report.get(k, ""))[:160]
                        for k in ("fps", "worst_gap_ms", "settle_ms", "screen", "poster", "gpu")}}
    while len(stats) > 10:
        stats.pop(next(iter(stats)))


stats = {}
wake = asyncio.Event()
watching = set()  # displays still playing the current trailer


@asynccontextmanager
async def lifespan(_):
    tasks = [asyncio.create_task(job()) for job in (poller, zidoo_heartbeat, browser_ping)]
    yield
    for task in tasks:
        task.cancel()
    display.save()


# --- Routes ---
app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


@app.get("/")
async def index():
    return HTMLResponse(display_page(), headers={"Cache-Control": "no-cache"})


@app.get("/poster/{key}/{width}x{height}.jpg")
def poster(key: str, width: int, height: int):
    if not (16 <= width <= 2160 and 16 <= height <= 3240):
        raise HTTPException(400, "Unsupported size")
    try:
        data = render_poster(key, width, height)
    except KeyError:
        raise HTTPException(404, "Poster is no longer available")
    # The key contains a hash of the image, so it can be cached for good.
    return Response(data, media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    first = not clients
    clients.add(websocket)
    try:
        if display.card["poster"] or display.offline:
            await websocket.send_json(display.message())
        if first:
            wake.set()
        while True:
            report = json.loads(await websocket.receive_text())
            alive[websocket] = time.monotonic()
            if isinstance(report, dict) and report.get("type") == "trailer_done":
                trailer_done(websocket, report)
            elif isinstance(report, dict) and report.get("type") == "fade":
                save_stats(websocket, report)
            elif isinstance(report, dict) and report.get("type") == "recovered":
                log.info("A display recovered by itself: %.80r", str(report.get("why")))
    except (WebSocketDisconnect, ValueError, RuntimeError):
        pass
    finally:
        clients.discard(websocket)
        alive.pop(websocket, None)
        trailer_done(websocket)


def allowed(login: HTTPBasicCredentials | None = Depends(HTTPBasic(auto_error=False))):
    """Asks for CONFIG_PASSWORD, if one is set. Any user name will do."""
    if CONFIG_PASSWORD and not (login and secrets.compare_digest(
            login.password.encode(), CONFIG_PASSWORD.encode())):
        raise HTTPException(401, "Password required", {"WWW-Authenticate": "Basic"})


def same_site(request: Request):
    """Refuse changes sent by some other website open in the same browser."""
    origin = request.headers.get("origin")
    if (request.headers.get("content-type", "").split(";")[0] != "application/json"
            or (origin and origin.split("://")[-1] != request.headers.get("host"))):
        raise HTTPException(403, "Changes must come from this site")


def kept():
    """False if settings would be lost with the container."""
    return not Path("/.dockerenv").exists() or os.path.ismount(DATA)


@app.get("/config", dependencies=[Depends(allowed)])
async def config_page():
    return HTMLResponse(CONFIG_PAGE, headers={"Cache-Control": "no-cache", "X-Frame-Options": "DENY"})


@app.get("/config/data", dependencies=[Depends(allowed)])
async def config_data():
    return {**cfg.public(), "offline": display.offline, "kept": kept(), "password": bool(CONFIG_PASSWORD)}


@app.post("/config/data", dependencies=[Depends(allowed), Depends(same_site)])
async def config_save(request: Request):
    try:
        changes = await request.json()
    except ValueError:
        changes = None
    if not isinstance(changes, dict):
        raise HTTPException(400, "Expected a JSON object")
    before = (cfg.zidoo_host, cfg.omdb_api_key, cfg.poster_rating, cfg.collections)
    clean, problems = cfg.check(changes)
    if problems:
        return JSONResponse({"problems": problems}, 422)
    try:
        cfg.reset() if changes.get("reset") is True else cfg.update(clean)
    except OSError as e:
        log.error("Could not save settings: %s", e)
        raise HTTPException(500, "The settings file could not be written")
    if cfg.zidoo_host != before[0]:
        display.new_player()
        library.forget()
    if display.trailer and not trailer_allowed(display.card["rating"]):
        display.trailer = None  # stop one that the new limit rules out
    if (cfg.poster_rating, cfg.collections) != before[2:]:
        display.next_poster = 0.0
    display.offline = not await asyncio.to_thread(display.zidoo.is_alive)
    key_works = None
    if cfg.omdb_api_key != before[1]:
        tomatoes.reset()
        if cfg.omdb_api_key:
            key_works = await asyncio.to_thread(tomatoes.key_works)
    wake.set()  # apply right away
    problem = await asyncio.to_thread(control4.works) if control4.on else None
    return {**await config_data(), "key_works": key_works, "control4_problem": problem}


# --- Choosing a movie from a phone ---
@app.get("/m")
async def short_link():
    return RedirectResponse("/movies")


@app.get("/qr.svg")
async def qr_code(request: Request):
    """Leads to the movie page, at the address in the settings or else the one this screen uses."""
    host = request.headers.get("host", "")
    if not cfg.qr_address and not re.fullmatch(r"[A-Za-z0-9.\-\[\]:]{1,100}", host):
        raise HTTPException(400, "Unusable address")
    out = io.BytesIO()
    segno.make((cfg.qr_address or f"{request.url.scheme}://{host}") + "/m", error="m", micro=False).save(
        out, kind="svg", border=3, light="#fff", omitsize=True)
    return Response(out.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-cache"})


@app.get("/movies")
async def movies_page():
    return HTMLResponse(MOVIES_PAGE, headers={"Cache-Control": "no-cache", "X-Frame-Options": "DENY"})


def from_zidoo(call, *args):
    try:
        return call(*args)
    except (requests.RequestException, ValueError, AttributeError, TypeError) as e:
        log.warning("Phone request failed: %s", e)
        raise HTTPException(502, "The Zidoo is not answering. Is it turned on?")


@app.get("/movies/filters")
def movies_filters():
    return from_zidoo(library.filters)


@app.get("/movies/filtered")
def movies_filtered(genre: str = "", show: str = "", album: int = 0, decade: int = 0):
    try:
        return from_zidoo(library.filtered, genre, show, album, decade)
    except LookupError as e:
        raise HTTPException(404, str(e))


@app.get("/movies/list/{kind}")
def movies_list(kind: str, q: str = "", id: int = 0):
    if kind == "all":
        return from_zidoo(library.all)
    if kind == "newest":
        return from_zidoo(library.newest)
    if kind == "search":
        return from_zidoo(library.search, q.strip()[:80]) if q.strip() else []
    if kind == "inside":
        return from_zidoo(library.inside, id)
    raise HTTPException(404, "No such list")


@app.get("/movies/thumb/{entry_id}.jpg")
def movies_thumb(entry_id: int):
    data = from_zidoo(library.thumb, entry_id)
    if data is None:
        raise HTTPException(404, "No poster")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/movies/about/{movie_id}")
def movies_about(movie_id: int):
    record = from_zidoo(library.zidoo.details, movie_id)
    info = movie_info(record)
    critics = tomatoes.score(info)
    return {"title": info.get("title") or info.get("name") or "", "rating": str(info.get("certification") or ""),
            "score": critics or format_score(info.get("voteAverage")), "critics": bool(critics),
            "runtime": format_runtime(info.get("runtime")), "release": format_release(info.get("releaseDate")),
            "minutes": info["runtime"] if isinstance(info.get("runtime"), int) else 0,
            "overview": str(info.get("overview") or ""), "formats": find_formats(record)}


VOTER = re.compile(r"[a-z0-9]{8,40}")


@app.get("/movies/state")
def movies_state(voter: str = ""):
    return {"playing": display.card["title"] if display.playing and not display.offline else "",
            "offline": display.offline, "feature": schedule.current(), "showings": schedule.all(), "pin": bool(cfg.play_pin), "control4": control4.on,
            "votes": votes.result(voter)}


async def phone_request(request: Request):
    """The JSON body of a phone's request, with a sensible movie id and name."""
    try:
        body = await request.json()
        body["id"] = int(body.get("id") or 0)
        body["name"] = str(body.get("name") or "")[:200]
        return body
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, "Unusable request")


async def with_pin(body: dict = Depends(phone_request)):
    if problem := gate.check(body.get("pin"), cfg.play_pin):
        raise HTTPException(401, problem)
    return body


@app.post("/movies/vote", dependencies=[Depends(same_site)])
async def movies_vote(body: dict = Depends(phone_request)):
    voter = str(body.get("voter") or "")
    if not VOTER.fullmatch(voter) or body["id"] <= 0 or not body["name"]:
        raise HTTPException(400, "Unusable request")
    try:
        return {"mine": votes.toggle(body["id"], body["name"], voter)}
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.post("/movies/votes/clear", dependencies=[Depends(same_site)])
async def movies_votes_clear(body: dict = Depends(with_pin)):
    votes.clear()
    return {}


def schedule_changed(before):
    """Bring the screen up to date; interrupt it only if today's movie is another one now."""
    now = schedule.current()
    if (now and now["id"]) != (before and before["id"]):
        display.trailer = None
        display.next_poster = 0.0
    wake.set()
    return {"feature": now, "showings": schedule.all()}


@app.post("/movies/schedule", dependencies=[Depends(same_site)])
async def movies_schedule(body: dict = Depends(with_pin)):
    """Plans a showing, or moves the one whose key is given."""
    if body["id"] <= 0 or not body["name"]:
        raise HTTPException(400, "Unusable request")
    before = schedule.current()
    try:
        schedule.put(body["id"], body["name"], float(body.get("at") or 0), float(body.get("day") or 0),
                     float(body.get("minutes") or 0), str(body.get("key") or ""))
    except (ValueError, TypeError, OverflowError) as e:
        raise HTTPException(400, str(e))
    except OSError:
        raise HTTPException(500, "The server could not save the schedule. Is its data folder writable?")
    return schedule_changed(before)


@app.post("/movies/schedule/cancel", dependencies=[Depends(same_site)])
async def movies_schedule_cancel(body: dict = Depends(with_pin)):
    before = schedule.current()
    schedule.cancel(str(body.get("key") or ""))
    return schedule_changed(before)


@app.post("/movies/play", dependencies=[Depends(same_site)])
async def movies_play(body: dict = Depends(with_pin)):
    if body["id"] <= 0:
        raise HTTPException(400, "Unusable request")
    before = display.expected
    display.expect(body["id"])  # before asking: the answer can come after the movie has begun
    mine = display.expected
    wake.set()
    try:
        done = await asyncio.to_thread(player.play, body["id"], body["name"] or "Movie", body.get("replace") is True)
        if done == "ignored" and display.expected is mine:
            display.expected = before
        elif done == "started":
            mine["not"] = None  # whatever played before has been stopped
    except Busy as e:
        display.expected = None
        return JSONResponse({"playing": str(e)}, 409)
    except Refused as e:
        display.expected = None
        raise HTTPException(502, str(e))
    except requests.RequestException as e:
        display.expected = None
        log.warning("Could not start a movie: %s", e)
        raise HTTPException(502, "The Zidoo is not answering. Is it turned on?")
    except ValueError as e:
        display.expected = None
        raise HTTPException(404, str(e))
    log.info("Started %r from a phone", body["name"])
    wake.set()
    return {"control4": control4.on}


@app.get("/playing")
async def playing():
    """What the Zidoo says is playing and which movie that was matched to."""
    v = display.video
    return {"zidoo": {k: v.get(k) for k in ("status", "title", "path", "currentPosition", "duration", "width", "audio")},
            "looked for": [f"{n} ({y})" if y else n for n, y in guesses(v)] if v else [],
            "matched": {"id": display.playing_id, "title": display.card["title"]} if display.playing else None,
            "waiting for": display.expected and display.expected["id"],
            "history": [{**x, "at": datetime.fromtimestamp(x["at"], timezone.utc).strftime("%H:%M:%S UTC")} for x in display.reports],
            "offline": display.offline, "library down": display.library_down, "screens": len(clients)}


@app.get("/stats")
async def fade_stats():
    """How smoothly the last fade ran on each screen."""
    return stats


@app.get("/trailers")
async def trailers_page():
    """Lists the recent movies and fills in their trailers one by one."""
    return HTMLResponse(TRAILERS_PAGE, headers={"Cache-Control": "no-cache"})


@app.get("/trailers/data")
def trailers_data():
    try:
        ids = display.recent_ids()
    except (requests.RequestException, ValueError, AttributeError) as e:
        log.warning("Could not list recent movies: %s", e)
        raise HTTPException(502, "The Zidoo did not answer")
    return {"every": cfg.trailer_every,
            "movies": [{"id": str(i), "name": display.names.get(i), "collection": i in display.groups} for i in ids]}


@app.get("/trailers/data/{entry}")
def trailers_entry(entry: str):
    """The movie shown for one entry, and its trailers."""
    entry_id = next((i for i in list(display.names) if str(i) == entry), None)
    if entry_id is None:
        raise HTTPException(404, "Not among the recent movies")
    try:
        movie_id = display.movie_for(entry_id)
        info = movie_info(display.zidoo.details(movie_id))
        title = info.get("title") or info.get("name") or display.names.get(entry_id)
        rating = str(info.get("certification") or "")
        found = display.zidoo.trailers(movie_id)
    except (requests.RequestException, ValueError, AttributeError, KeyError) as e:
        log.warning("Trailer check for %s failed: %s", entry, e)
        raise HTTPException(502, "The Zidoo did not answer for this movie")
    return {"id": str(movie_id), "title": title, "rating": rating, "allowed": trailer_allowed(rating),
            "trailers": [{"id": t, "blocked": t in display.unplayable} for t in found]}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000, reload=False)
