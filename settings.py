"""Settings for the poster display.

Each one starts from its environment variable (the compose file). Whatever is
changed on the /config page is saved to settings.json and wins over that.
"""
import json
import logging
import os
import re
from pathlib import Path

log = logging.getLogger("uvicorn.error")


def text(limit):
    def check(value):
        value = str(value).strip()
        if not value or len(value) > limit:
            raise ValueError(f"Enter 1 to {limit} characters.")
        return value
    return check


def host(value):
    value = re.sub(r"^https?://", "", str(value).strip()).rstrip("/")
    match = re.fullmatch(r"([A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?)(?::(\d{1,5}))?", value)
    if not match or (match[3] and not 0 < int(match[3]) < 65536):
        raise ValueError("Enter an address such as 192.168.1.50 or 192.168.1.50:9529.")
    return value if match[3] else f"{value}:9529"


def web_address(value):
    """Blank, or where phones reach this service, used just as given: movies.home:8080."""
    value = str(value).strip().rstrip("/")
    if not value:
        return ""
    match = re.fullmatch(r"(?:(https?)://)?([A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?)(?::(\d{1,5}))?", value, re.I)
    if not match or (match[3] and not 0 < int(match[3]) < 65536):
        raise ValueError("Enter only a name and, if needed, a port, such as movies.home:8080.")
    return f"{(match[1] or 'http').lower()}://{match[2].lower()}" + (f":{int(match[3])}" if match[3] else "")


def control4_host(value):
    value = str(value).strip()
    if not value:
        return ""
    value = host(value)
    return value if not value.endswith(":9529") else value[:-4] + "8377"


def control4_key(value):
    value = str(value).strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{0,64}", value):
        raise ValueError("Copy the key exactly as the driver shows it.")
    return value


def whole(low, high):
    def check(value):
        if isinstance(value, bool) or not re.fullmatch(r"\d{1,6}", str(value).strip()):
            raise ValueError(f"Enter a whole number from {low} to {high}.")
        if not low <= int(value) <= high:
            raise ValueError(f"Enter a whole number from {low} to {high}.")
        return int(value)
    return check


def choice(*options):
    def check(value):
        value = str(value).strip().lower()
        if value not in options:
            raise ValueError(f"Choose one of: {', '.join(options)}.")
        return value
    return check


def on_off(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("on", "1", "true", "yes")


def api_key(value):
    value = str(value).strip()
    if not re.fullmatch(r"[A-Za-z0-9]{0,64}", value):
        raise ValueError("The key should contain only letters and digits.")
    return value


def pin(value):
    value = str(value).strip()
    if not re.fullmatch(r"(\d{4,8})?", value):
        raise ValueError("Use 4 to 8 digits.")
    return value


FIELDS = {  # name: (environment variable, default, check)
    "theater_name": ("THEATER_NAME", "Cinema", text(60)),
    "zidoo_host": ("ZIDOO_HOST", "", host),
    "display_style": ("DISPLAY_STYLE", "modern", choice("modern", "lightbox")),
    "display_rotate": ("DISPLAY_ROTATE", "0", choice("0", "90", "270")),
    "refresh_time": ("REFRESH_TIME", 10, whole(3, 3600)),         # seconds
    "recent_count": ("RECENT_COUNT", 20, whole(1, 500)),          # movies
    "poster_history": ("POSTER_HISTORY", 20, whole(1, 1440)),     # minutes
    "poster_rating": ("POSTER_RATING", "any", choice("any", "g", "pg", "pg-13", "r")),
    "collections": ("COLLECTIONS", "release", choice("release", "added", "poster")),
    "takeover": ("TAKEOVER", "day", choice("day", "1", "2", "3", "4", "6", "8", "12")),  # hours before a showing
    "coming_every": ("COMING_EVERY", 10, whole(0, 1000)),         # posters, 0 = off
    "trailer_every": ("TRAILER_EVERY", 15, whole(0, 1000)),       # minutes, 0 = off
    "trailer_rating": ("TRAILER_RATING", "any", choice("any", "g", "pg", "pg-13", "r")),
    "trailer_limit": ("TRAILER_LIMIT", 240, whole(0, 900)),       # seconds, 0 = all of it
    "trailer_size": ("TRAILER_SIZE", "large", choice("whole", "large", "larger", "fill")),
    "trailer_sound": ("TRAILER_SOUND", False, on_off),
    "show_qr": ("SHOW_QR", True, on_off),
    "qr_address": ("QR_ADDRESS", "", web_address),  # blank = the address the poster screen uses
    "play_pin": ("PLAY_PIN", "", pin),                            # empty = no PIN
    "control4_on": ("CONTROL4", False, on_off),
    "control4_host": ("CONTROL4_HOST", "", control4_host),
    "control4_key": ("CONTROL4_KEY", "", control4_key),
    "omdb_api_key": ("OMDB_API_KEY", "", api_key),
}
SECRETS = ("omdb_api_key", "play_pin", "control4_key")  # never sent to the browser


class Settings:
    def __init__(self, folder):
        self.path = Path(folder) / "settings.json"
        self.base = {}   # from the environment
        self.saved = {}  # from the page
        for name, (var, default, check) in FIELDS.items():
            raw = os.getenv(var, "").strip().strip("'\"")
            self.base[name] = self._clean(name, raw, default, var) if raw else default
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
            self.saved = {k: v for k, v in ((k, self._clean(k, v, None, "saved " + k))
                                            for k, v in stored.items() if k in FIELDS) if v is not None}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            log.warning("Ignoring %s: %s", self.path, e)

    @staticmethod
    def _clean(name, value, fallback, label):
        try:
            return FIELDS[name][2](value)
        except ValueError as e:
            log.warning("Ignoring %s: %s", label, e)
            return fallback

    def __getattr__(self, name):
        if name in FIELDS:
            return self.saved.get(name, self.base[name])
        raise AttributeError(name)

    def check(self, changes):
        """(clean values, {name: problem}) for a submitted form."""
        clean, problems = {}, {}
        for name, value in changes.items():
            if name not in FIELDS:
                continue
            try:
                clean[name] = FIELDS[name][2](value)
            except ValueError as e:
                problems[name] = str(e)
        return clean, problems

    def update(self, clean):
        """Save new values. Ones equal to the environment's are not stored, so
        later edits to the compose file still reach them."""
        saved = {k: v for k, v in {**self.saved, **clean}.items() if v != self.base[k]}
        self._write(saved)
        self.saved = saved

    def reset(self):
        self._write({})
        self.saved = {}

    def _write(self, values):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # holds a key
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(values, f, indent=2)
        os.replace(temp, self.path)

    def public(self):
        values = {n: getattr(self, n) for n in FIELDS if n not in SECRETS}
        return {**values, "omdb_key_set": bool(self.omdb_api_key), "play_pin_set": bool(self.play_pin),
                "control4_key_set": bool(self.control4_key),
                 "changed": sorted(self.saved)}
