#!/usr/bin/env python3
"""
rtorrent-autograb
==================
A single-file server-side daemon that:

  1. Watches one or more IRC "announce" channels for new-release messages.
  2. Polls one or more RSS/Atom feeds, or web pages with torrent links, for
     new items.
  3. Runs each candidate release through user-defined filters (name
     keywords, quality tags, codec tags, regex, size range).
  4. Adds anything that matches straight into rtorrent over its XML-RPC/SCGI
     interface (the same interface ruTorrent/pyrocore/rtorrent_gui.py use).

This process does NOT open any network listener of its own -- no web
server, no extra port to firewall. Its config is a plain JSON file, and it
watches that file's mtime and hot-reloads whenever it changes, so it can be
edited by hand, by a script, or (see rtorrent_gui.py's "Automation..."
dialog) remotely by overwriting the file over the SSH connection you
already use to reach rtorrent -- the same `ssh user@host "cat > path"`
mechanism the GUI uses for everything else. Recent grabs are appended to a
small JSON activity log next to the config, for the same reason: the GUI
reads it with a plain `ssh ... cat`, no API needed.

Runs entirely on the same machine as rtorrent (or anywhere with RPC access
to it). No third-party dependencies -- standard library only.

Quick start
-----------
    python3 rtorrent_autograb.py --init
        # writes ~/.config/rtorrent-autograb/config.json and prints the
        # paths to paste into the GUI's Settings dialog (Automation
        # section). The GUI reaches them over the SSH connection it
        # already has configured -- nothing else to set up.

    # edit the "rtorrent" section (socket path / host+port) by hand, then
    # manage sources and filters from the GUI's Automation dialog.

    python3 rtorrent_autograb.py
        # runs in the foreground; Ctrl-C to stop. Put it behind systemd
        # or `screen -dm` for a real deployment (see --help).

Config lives in a single JSON file (default: ~/.config/rtorrent-autograb/
config.json, override with --config). Whenever that file's contents
change on disk -- from any source -- this process notices within a few
seconds and restarts only the watchers whose settings actually changed.
"""

import argparse
import copy
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import socket
import ssl
import threading
import time
import xml.etree.ElementTree as ET
import xmlrpc.client as xmlrpclib
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit
from urllib.request import Request, urlopen

# --------------------------------------------------------------------------
# Paths & logging
# --------------------------------------------------------------------------

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "rtorrent-autograb"
DEFAULT_CONFIG_FILE = DEFAULT_CONFIG_DIR / "config.json"
DEFAULT_STATE_FILE = DEFAULT_CONFIG_DIR / "seen.json"

log = logging.getLogger("autograb")


def setup_logging(verbose=False):
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s [%(threadName)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

DEFAULT_FILTER = {
    "name": "New filter",
    "enabled": True,
    # OR by default: name must contain at least one of these. Set
    # include_mode to "all" to require every keyword to be present instead
    # (AND) -- e.g. "bike, car" with mode "any" matches a release mentioning
    # either word; with mode "all" it only matches one mentioning both.
    "include_keywords": [],
    "include_mode": "any",    # "any" (OR, default) or "all" (AND)
    "exclude_keywords": [],   # always OR: release is rejected if it contains ANY of these
    "regex": "",              # optional extra regex the name must match
    "quality": [],            # e.g. ["1080p", "2160p"] - OR: name must contain at least one (if any given)
    "codecs": [],             # e.g. ["x265", "x264"] - OR: name must contain at least one (if any given)
    "min_size_mb": 0,         # 0 = no minimum
    "max_size_mb": 0,         # 0 = no maximum
    "download_dir": "",       # override rtorrent's default download dir for matches
}

DEFAULT_IRC_SOURCE = {
    "id": "",
    "enabled": True,
    "name": "New IRC source",
    "server": "",
    "port": 6697,
    "tls": True,
    "tls_verify": True,
    "nick": "autograb_" + secrets.token_hex(3),
    "server_password": "",
    "nickserv_password": "",
    "channels": [],           # ["#announce"]
    "invite_command": "",     # e.g. "PRIVMSG BotServ :INVITE #announce" - sent once after connecting
    # Optional regex with named groups (?P<name>...) and (?P<url>...) applied
    # to each channel message. Leave blank to use the built-in generic
    # extractor (first magnet: link or *.torrent URL in the line, name =
    # rest of the line).
    "line_regex": "",
    "use_global_filters": True,
    "filters": [],
}

DEFAULT_RSS_SOURCE = {
    "id": "",
    "enabled": True,
    "name": "New RSS feed",
    "url": "",
    "poll_interval_sec": 300,
    "use_global_filters": True,
    "filters": [],
}

DEFAULT_CONFIG = {
    "rtorrent": {
        "mode": "unix",             # "unix" or "tcp"
        "socket_path": "",          # e.g. /home/user/.rtorrent.sock (local path, this runs on the server)
        "host": "127.0.0.1",
        "port": 5000,
        "download_dir": "",         # default dir for new torrents; blank = rtorrent's own default
    },
    # Safety limits across all sources; 0 = off. Whatever they hold back isn't
    # marked seen, so feed items are retried for as long as the feed lists them.
    "limits": {
        "max_grabs_per_day": 0,     # in any 24-hour period
        "min_free_gib": 0,          # keep at least this much free on the download disk
    },
    "user_agent": "rtorrent-autograb/1.0",
    "dedupe_max": 5000,
    # Filters shared by every source that has use_global_filters on, tried
    # after the source's own.
    "global_filters": [],
    "irc_sources": [],
    "rss_sources": [],
}


class ConfigError(Exception):
    pass


def write_json(path: Path, obj, indent=None):
    """Atomically replaces `path`, readable only by the current user (the
    config holds IRC passwords and feed URLs with passkeys)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump(obj, f, indent=indent)
    tmp.replace(path)


class ConfigStore:
    """Thread-safe holder for the live config, backed by a JSON file. There
    is no API mutating this in-process: the file is expected to be edited
    externally (by hand, or by the GUI overwriting it over SSH), so every
    read checks the file's mtime and transparently reloads + bumps a
    version counter when it has changed, which is what the watcher threads
    poll to know when to reconnect with new settings.

    Raises ConfigError if the file is unreadable at startup. If it becomes
    unreadable later (e.g. a typo in a hand edit), the last good config stays
    in effect."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._version = 0
        self._mtime = None
        self._cfg = self._load()
        self._record_mtime_locked()

    def _load(self):
        if not self.path.exists():
            return copy.deepcopy(DEFAULT_CONFIG)
        try:
            with open(self.path, "r") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object at the top level")
            return _normalize_config(data)
        except (ValueError, OSError) as e:  # JSONDecodeError is a ValueError
            raise ConfigError(f"Cannot read config {self.path}: {e}")

    def _record_mtime_locked(self):
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            self._mtime = None

    def _save_locked(self):
        write_json(self.path, self._cfg, indent=2)
        self._record_mtime_locked()

    def _maybe_reload_locked(self):
        try:
            current_mtime = self.path.stat().st_mtime
        except OSError:
            return
        if self._mtime is None or current_mtime != self._mtime:
            self._mtime = current_mtime
            try:
                self._cfg = self._load()
            except ConfigError as e:
                log.error("%s -- keeping the previous settings until it's fixed.", e)
                return
            self._version += 1
            log.info("Config file changed on disk; reloaded.")

    def get(self):
        with self._lock:
            self._maybe_reload_locked()
            return copy.deepcopy(self._cfg)

    def version(self):
        with self._lock:
            self._maybe_reload_locked()
            return self._version

    def replace(self, new_cfg):
        """Validates and writes a whole new config. Used by --init; a
        running daemon picks up file changes on its own (see above), so
        nothing else needs to call this."""
        new_cfg = _normalize_config(new_cfg)
        with self._lock:
            self._cfg = new_cfg
            self._version += 1
            self._save_locked()


    def mutate(self, fn):
        """Runs fn(cfg_dict) to modify the config in place, then persists."""
        with self._lock:
            fn(self._cfg)
            self._cfg = _normalize_config(self._cfg)
            self._version += 1
            self._save_locked()


def _deep_update(base, overrides):
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_update(base[k], v)
        else:
            base[k] = v


def _normalize_filter(f):
    out = copy.deepcopy(DEFAULT_FILTER)
    _deep_update(out, f if isinstance(f, dict) else {})
    return out


def _stable_id(*parts):
    """Id for a source written by hand without one. Derived from what the
    source points at rather than random: dedupe keys include the id, so a new
    one on every start would make everything in a feed look new again."""
    return hashlib.sha1("|".join(map(str, parts)).encode("utf-8", "replace")).hexdigest()[:8]


def _normalize_irc_source(s):
    out = copy.deepcopy(DEFAULT_IRC_SOURCE)
    _deep_update(out, s if isinstance(s, dict) else {})
    if not out["id"]:
        out["id"] = _stable_id("irc", out["server"], out["port"])
    out["filters"] = [_normalize_filter(f) for f in out.get("filters") or []]
    return out


def _normalize_rss_source(s):
    out = copy.deepcopy(DEFAULT_RSS_SOURCE)
    _deep_update(out, s if isinstance(s, dict) else {})
    if not out["id"]:
        out["id"] = _stable_id("rss", out["url"])
    out["filters"] = [_normalize_filter(f) for f in out.get("filters") or []]
    return out


def _normalize_config(cfg):
    out = copy.deepcopy(DEFAULT_CONFIG)
    _deep_update(out, cfg if isinstance(cfg, dict) else {})
    out["global_filters"] = [_normalize_filter(f) for f in out.get("global_filters") or []]
    out["irc_sources"] = [_normalize_irc_source(s) for s in out.get("irc_sources") or []]
    out["rss_sources"] = [_normalize_rss_source(s) for s in out.get("rss_sources") or []]
    for key in DEFAULT_CONFIG["limits"]:
        try:
            out["limits"][key] = max(0, int(out["limits"][key]))
        except (TypeError, ValueError):
            # Refuse rather than guess: treating it as 0 would turn the limit off.
            raise ValueError(f"limits.{key} must be a whole number")
    for sources in (out["irc_sources"], out["rss_sources"]):
        used = set()
        for s in sources:  # two sources sharing an id would hide one of them
            base, n = s["id"], 2
            while s["id"] in used:
                s["id"] = f"{base}-{n}"
                n += 1
            used.add(s["id"])
    return out


# --------------------------------------------------------------------------
# Grab log (recent matches). Persisted to disk so the GUI's Automation
# dialog can show it by reading the file over SSH -- no API needed.
# --------------------------------------------------------------------------

class GrabLog:
    def __init__(self, path: Path, cap=500):
        self.path = path
        self.cap = cap
        self._lock = threading.RLock()
        self._entries = self._load()
        self._mtime = self._stat_mtime()

    def _stat_mtime(self):
        try:
            return self.path.stat().st_mtime
        except OSError:
            return None

    def _load(self):
        if self.path.exists():
            try:
                with open(self.path, "r") as f:
                    data = json.load(f)
                return list(data.get("entries", []))[-self.cap:]
            except (json.JSONDecodeError, OSError):
                pass
        return []

    def _reload_if_changed_externally_locked(self):
        """If something outside this process rewrote the file since we last
        touched it -- e.g. the GUI's "Clear log" button writing an empty
        file over SSH -- reload from disk instead of blindly appending to
        our in-memory copy, which would otherwise silently resurrect
        everything the external write just cleared on the very next add()."""
        current = self._stat_mtime()
        if current != self._mtime:
            self._entries = self._load()
            self._mtime = current

    def _save_locked(self):
        # A full disk must not take the watcher threads down with it.
        try:
            write_json(self.path, {"entries": self._entries}, indent=2)
        except OSError as e:
            log.error("Could not write activity log %s: %s", self.path, e)
        self._mtime = self._stat_mtime()

    def add(self, source_type, source_name, name, status, detail=""):
        with self._lock:
            self._reload_if_changed_externally_locked()
            self._entries.append({
                "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "source_type": source_type,
                "source_name": source_name,
                "name": name,
                "status": status,   # "added" | "filtered_out" | "held" | "error" | "duplicate"
                "detail": detail,
            })
            if len(self._entries) > self.cap:
                self._entries = self._entries[-self.cap:]
            self._save_locked()

    def recent(self, limit=200):
        with self._lock:
            return list(self._entries[-limit:][::-1])


# Set up for real in cmd_run() once we know the log path; Watcher methods
# reference this module-level name via `grab_log.add(...)`.
grab_log = None


# --------------------------------------------------------------------------
# Dedupe store (persisted so RSS items we've already grabbed don't get
# re-added every poll; IRC doesn't strictly need this but shares the store)
# --------------------------------------------------------------------------

class SeenStore:
    def __init__(self, path: Path, cap=5000):
        self.path = path
        self.cap = cap
        self._lock = threading.RLock()
        self._seen = []          # ordered list, oldest first, for eviction
        self._seen_set = set()
        self._load()
        self._mtime = self._stat_mtime()

    def _stat_mtime(self):
        try:
            return self.path.stat().st_mtime
        except OSError:
            return None

    def _load(self):
        if self.path.exists():
            try:
                with open(self.path, "r") as f:
                    data = json.load(f)
                self._seen = list(data.get("seen", []))
                self._seen_set = set(self._seen)
            except (json.JSONDecodeError, OSError):
                pass

    def _reload_if_changed_externally_locked(self):
        """Same idea as GrabLog's: pick up an external rewrite (e.g. the
        GUI's "Reset dedupe" button clearing this file over SSH) instead of
        only ever seeing our own in-memory copy, which would otherwise
        ignore the reset until the whole process restarts."""
        current = self._stat_mtime()
        if current != self._mtime:
            self._seen = []
            self._seen_set = set()
            self._load()
            self._mtime = current

    def _save(self):
        try:
            write_json(self.path, {"seen": self._seen})
        except OSError as e:
            log.error("Could not write dedupe store %s: %s", self.path, e)
        self._mtime = self._stat_mtime()

    def has(self, key):
        with self._lock:
            self._reload_if_changed_externally_locked()
            return key in self._seen_set

    def mark(self, key):
        """Records key as seen (idempotent). Only call this once something
        has actually been added to rtorrent -- see the comment in
        Watcher.handle_candidate for why filtered-out items must NOT be
        marked seen here."""
        with self._lock:
            self._reload_if_changed_externally_locked()
            if key in self._seen_set:
                return
            self._seen.append(key)
            self._seen_set.add(key)
            if len(self._seen) > self.cap:
                drop = self._seen[: len(self._seen) - self.cap]
                self._seen = self._seen[len(self._seen) - self.cap:]
                self._seen_set.difference_update(drop)
            self._save()

    def clear(self):
        """Wipes the dedupe store. Needed after upgrading from a version
        that had the old "mark seen before checking filters" bug: anything
        that was merely looked-at-and-rejected under that bug is stuck
        marked seen forever, and no amount of loosening filters afterward
        will bring it back without clearing this."""
        with self._lock:
            self._seen = []
            self._seen_set = set()
            self._save()


# --------------------------------------------------------------------------
# Result of the latest check of each feed/page, for the GUI to display
# --------------------------------------------------------------------------

class SourceStatus:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._status = {}   # source id -> {"time", "items", "error"}

    def record(self, source_id, items=0, error=""):
        with self._lock:
            self._status[source_id] = {
                "time": datetime.now(timezone.utc).isoformat(), "items": items, "error": error,
            }
            self._save_locked()

    def keep_only(self, source_ids):
        with self._lock:
            self._status = {k: v for k, v in self._status.items() if k in source_ids}
            self._save_locked()

    def _save_locked(self):
        try:
            write_json(self.path, self._status)
        except OSError as e:
            log.error("Could not write %s: %s", self.path, e)


# Set up in cmd_run(), like grab_log.
source_status = None


# --------------------------------------------------------------------------
# Safety limits
# --------------------------------------------------------------------------

class LimitReached(Exception):
    """A match that's being held back. The text goes in the activity log, so
    keep changing numbers out of it or every poll would log it again."""


class GrabCounter:
    """Times of the grabs in the last 24 hours, persisted so that restarting
    the daemon doesn't start a new allowance."""

    PERIOD = 24 * 3600

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._times = []
        try:
            self._times = [float(t) for t in json.loads(path.read_text())["grabs"]]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.error("Could not read %s (%s); counting grabs from zero", path, e)

    def reserve(self, limit):
        """Counts one grab up front, so watchers running at the same time
        can't both take the last slot. Returns a token for release()."""
        with self._lock:
            now = time.time()
            self._times = [t for t in self._times if now - self.PERIOD < t <= now]
            if limit and len(self._times) >= limit:
                raise LimitReached(f"daily limit of {limit} grab(s) reached")
            self._times.append(now)
            self._save_locked()
            return now

    def release(self, token):
        """Gives a reservation back when nothing was added after all."""
        with self._lock:
            if token in self._times:
                self._times.remove(token)
                self._save_locked()

    def _save_locked(self):
        try:
            write_json(self.path, {"grabs": self._times})
        except OSError as e:
            log.error("Could not write %s: %s", self.path, e)


# Set up in cmd_run(), like grab_log.
grab_counter = None


def check_free_space(rpc, download_dir, size_bytes, min_free_gib):
    """Raises LimitReached if adding this torrent would leave less than
    min_free_gib on the download disk once it and every unfinished download
    already on that disk are complete. Reads the disk directly, so it needs
    the daemon to run on the same machine as rtorrent."""
    if not min_free_gib:
        return
    cwd = rpc.call("system.cwd")

    def existing(path):
        """The path, or its nearest parent that exists already."""
        p = Path(cwd, os.path.expanduser(path or "."))
        while not p.exists() and p != p.parent:
            p = p.parent
        return p

    target = existing(download_dir or rpc.call("directory.default"))
    device = target.stat().st_dev
    # Free space alone isn't enough: ten torrents added a minute ago have
    # hardly used any of theirs yet.
    pending = sum(
        left for left, directory in
        rpc.call("d.multicall2", "", "main", "d.left_bytes=", "d.directory=")
        if left > 0 and existing(directory).stat().st_dev == device
    )
    remaining = shutil.disk_usage(target).free - pending - (size_bytes or 0)
    if remaining < min_free_gib * 1024 ** 3:
        raise LimitReached(f"would leave less than {min_free_gib} GiB free on the disk of {target}")


# --------------------------------------------------------------------------
# Filter matching
# --------------------------------------------------------------------------

def _keyword_present(lname: str, keyword: str) -> bool:
    """True if `keyword` appears in `lname` as a standalone token, not glued
    to other letters/digits on either side. Release names delimit real tags
    with dots/dashes/underscores/spaces/brackets ("Movie.2026.TS.x264"), so
    this is what makes an exclude keyword like "ts" (telesync) correctly
    leave "YTS" alone -- a plain substring check would match the "ts" inside
    "YTS" too, since "y" isn't a boundary character. Falls back to a plain
    substring check only if the keyword can't be turned into a valid regex
    (shouldn't happen, since it's escaped first).

    Spaces in a phrase match any run of separators, so "breaking bad" finds
    "Breaking.Bad.S01" and "breaking_bad" too."""
    phrase = r"[\s._-]+".join(re.escape(word) for word in keyword.split())
    pattern = r"(?<![a-z0-9])" + phrase + r"(?![a-z0-9])"
    try:
        return re.search(pattern, lname) is not None
    except re.error:
        return keyword in lname


def filter_matches_verbose(name: str, size_bytes, filt: dict):
    """Same checks as filter_matches(), but also returns a human-readable
    reason for the result -- this is what makes "why didn't this get
    grabbed" answerable from the activity log instead of guesswork."""
    if not filt.get("enabled", True):
        return False, "filter is disabled"
    lname = name.lower()

    include = [k.lower() for k in filt.get("include_keywords", []) if k and k.strip()]
    if include:
        mode = filt.get("include_mode", "any")
        if mode == "all":
            missing = [k for k in include if not _keyword_present(lname, k)]
            if missing:
                return False, f"missing required keyword(s): {', '.join(missing)}"
        else:
            if not any(_keyword_present(lname, k) for k in include):
                return False, f"name doesn't contain any of: {', '.join(include)}"

    exclude = [k.lower() for k in filt.get("exclude_keywords", []) if k and k.strip()]
    hit = next((k for k in exclude if _keyword_present(lname, k)), None)
    if hit:
        return False, f"excluded by keyword: {hit}"

    regex = (filt.get("regex") or "").strip()
    if regex:
        try:
            if not re.search(regex, name, re.IGNORECASE):
                return False, f"didn't match regex: {regex}"
        except re.error as e:
            log.warning("Invalid regex in filter %r: %s", filt.get("name"), e)
            return False, f"filter's regex is invalid: {e}"

    quality = [q.lower() for q in filt.get("quality", []) if q and q.strip()]
    if quality and not any(_keyword_present(lname, q) for q in quality):
        return False, f"no matching quality tag (wanted one of: {', '.join(quality)})"

    codecs = [c.lower() for c in filt.get("codecs", []) if c and c.strip()]
    if codecs and not any(_keyword_present(lname, c) for c in codecs):
        return False, f"no matching codec tag (wanted one of: {', '.join(codecs)})"

    if size_bytes is not None:
        size_mb = size_bytes / (1024 * 1024)
        min_mb = filt.get("min_size_mb") or 0
        max_mb = filt.get("max_size_mb") or 0
        if min_mb and size_mb < min_mb:
            return False, f"size {size_mb:.0f}MB is below the {min_mb}MB minimum"
        if max_mb and size_mb > max_mb:
            return False, f"size {size_mb:.0f}MB is above the {max_mb}MB maximum"

    return True, "matched"


def filter_matches(name: str, size_bytes, filt: dict):
    return filter_matches_verbose(name, size_bytes, filt)[0]


def effective_filters(source, cfg):
    """The source's own filters, then the global ones unless it opted out."""
    filters = list(source.get("filters") or [])
    if source.get("use_global_filters", True):
        filters += cfg.get("global_filters") or []
    return filters


def first_matching_filter(name, size_bytes, filters):
    for f in filters:
        if filter_matches(name, size_bytes, f):
            return f
    return None


def first_matching_filter_verbose(name, size_bytes, filters):
    """Returns (matched_filter_or_None, [(filter_name, reason), ...]).
    The reasons list covers every filter that was tried, so a caller can
    show exactly why none of them matched."""
    reasons = []
    for f in filters:
        ok, reason = filter_matches_verbose(name, size_bytes, f)
        if ok:
            return f, reasons
        reasons.append((f.get("name", "?"), reason))
    return None, reasons


# --------------------------------------------------------------------------
# rtorrent XML-RPC/SCGI client (local -- this daemon runs on the same box)
# --------------------------------------------------------------------------

class RPCError(Exception):
    pass


def _scgi_wrap(body: bytes) -> bytes:
    headers = [("CONTENT_LENGTH", str(len(body))), ("SCGI", "1")]
    header_str = "".join(f"{k}\0{v}\0" for k, v in headers)
    return f"{len(header_str)}:{header_str}".encode("utf-8") + b"," + body


class RTorrentRPC:
    def __init__(self, mode, socket_path=None, host=None, port=None, timeout=10):
        self.mode = mode
        self.socket_path = socket_path
        self.host = host
        self.port = port
        self.timeout = timeout

    def _connect(self):
        if self.mode == "unix":
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(self.timeout)
            s.connect(self.socket_path)
        else:
            s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        return s

    def call(self, method, *args):
        body = xmlrpclib.dumps(args, methodname=method).encode("utf-8")
        request = _scgi_wrap(body)
        sock = self._connect()
        try:
            sock.sendall(request)
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            chunks = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
        finally:
            sock.close()
        raw = b"".join(chunks)
        sep = raw.find(b"\r\n\r\n")
        if sep == -1:
            raise RPCError("Malformed SCGI response from rtorrent")
        body = raw[sep + 4:]
        try:
            result, _ = xmlrpclib.loads(body)
        except xmlrpclib.Fault as e:
            raise RPCError(f"rtorrent RPC fault: {e}")
        return result[0] if result else None

    def ping(self):
        self.call("system.client_version")


def make_rpc(rt_cfg):
    if rt_cfg["mode"] == "unix":
        return RTorrentRPC("unix", socket_path=rt_cfg["socket_path"])
    return RTorrentRPC("tcp", host=rt_cfg["host"], port=rt_cfg["port"])


class MagnetRedirect(Exception):
    """A download link turned out to lead to a magnet link."""

    def __init__(self, uri):
        super().__init__(uri)
        self.uri = uri


MAX_TORRENT_BYTES = 32 * 1024 * 1024


def download_torrent(url: str, user_agent: str, follow_page=True) -> bytes:
    """Fetches a .torrent file. The URL comes from a feed or an IRC channel,
    so it's only allowed to point at the web, not at files on this server.
    If it leads to a web page about one torrent, the download link on that page
    is followed. Raises MagnetRedirect if it turns out to be a magnet link."""
    if urlsplit(url).scheme.lower() not in ("http", "https"):
        raise ValueError(f"unsupported link (need magnet:, http: or https:): {url[:100]}")
    # Escape spaces and non-ASCII characters; leaves existing %xx escapes alone.
    url = quote(url, safe="%/:=&?~#+!$,;'@()*[]")
    try:
        with urlopen(Request(url, headers={"User-Agent": user_agent}), timeout=30) as resp:
            data = resp.read(MAX_TORRENT_BYTES + 1)
            final_url = resp.geturl()
    except HTTPError as e:  # urllib refuses to follow redirects to non-web links
        target = e.headers.get("Location") or ""
        if 300 <= e.code < 400 and is_magnet(target):
            raise MagnetRedirect(target)
        raise
    if len(data) > MAX_TORRENT_BYTES:
        raise ValueError("file is too large to be a .torrent")
    if follow_page and looks_like_html(data):
        link = find_download_link(data, final_url)
        if link and is_magnet(link):
            raise MagnetRedirect(link)
        if link:
            return download_torrent(link, user_agent, follow_page=False)
    return data


def _bdecode(data, pos=0, depth=0):
    """Minimal bencode decoder. Returns (value, next position)."""
    if depth > 50:
        raise ValueError("nested too deeply")
    kind = data[pos:pos + 1]
    if kind == b"i":
        end = data.index(b"e", pos)
        return int(data[pos + 1:end]), end + 1
    if kind in (b"l", b"d"):
        items = []
        pos += 1
        while data[pos:pos + 1] != b"e":
            value, pos = _bdecode(data, pos, depth + 1)
            items.append(value)
        if kind == b"l":
            return items, pos + 1
        return dict(zip(items[::2], items[1::2])), pos + 1
    colon = data.index(b":", pos)
    end = colon + 1 + int(data[pos:colon])
    if end > len(data) or end <= colon:
        raise ValueError("truncated")
    return data[colon + 1:end], end


def torrent_size(data: bytes) -> int:
    """Total size in bytes of what a .torrent file downloads. Raises
    ValueError if it isn't one -- rtorrent itself reports success even when
    handed garbage, so this is also the check that the download was real."""
    try:
        info = _bdecode(data)[0][b"info"]
        if b"files" in info:
            return sum(f[b"length"] for f in info[b"files"])
        return int(info[b"length"])
    except (ValueError, KeyError, TypeError, IndexError):
        raise ValueError(
            "link did not return a .torrent file (a login or details page instead?)"
        )


def magnet_size(uri: str):
    """Size from a magnet link's optional xl= field, or None."""
    xl = parse_qs(urlsplit(uri).query).get("xl", [""])[0]
    return int(xl) if xl.isascii() and xl.isdigit() and int(xl) else None


def is_magnet(uri: str) -> bool:
    return uri.lower().startswith("magnet:")


def add_to_rtorrent(rpc: RTorrentRPC, uri: str, data, download_dir: str):
    """Adds a magnet URI, or the raw bytes of a .torrent file if data is
    given. Returns nothing; raises on failure."""
    extra_cmds = []
    if download_dir:
        safe_dir = download_dir.replace('"', '\\"')
        extra_cmds.append(f'd.directory.set="{safe_dir}"')
    if data is None:
        rpc.call("load.start", "", uri, *extra_cmds)
    else:
        rpc.call("load.raw_start", "", xmlrpclib.Binary(data), *extra_cmds)


# --------------------------------------------------------------------------
# RSS / Atom parsing (stdlib xml.etree only, no feedparser dependency)
# --------------------------------------------------------------------------

ATOM_NS = "{http://www.w3.org/2005/Atom}"
TORZNAB_ATTR = "{http://torznab.com/schemas/2015/feed}attr"  # Jackett, Prowlarr


def parse_feed(raw_bytes):
    """Returns a list of dicts: {guid, title, url, size_bytes}. Handles
    basic RSS 2.0 <item> and Atom <entry> shapes; good enough for the vast
    majority of tracker/announce feeds without pulling in a dependency."""
    root = ET.fromstring(raw_bytes)
    if root.tag == "error":  # e.g. a wrong API key
        raise ValueError(f"feed returned an error: {root.get('description') or root.get('code')}")
    items = []

    # RSS 2.0: <rss><channel><item>...
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link or title).strip()
        size_bytes = None
        enclosure = item.find("enclosure")
        if enclosure is not None:
            url_attr = enclosure.get("url")
            if url_attr:
                link = url_attr.strip()
            length = enclosure.get("length")
            if length and length.isdigit():
                size_bytes = int(length) or None  # many feeds send 0 for "unknown"
        attrs = {el.get("name"): el.get("value") for el in item.findall(TORZNAB_ATTR)}
        # Unlike the enclosure's length, these are always the content's size.
        size = (item.findtext("size") or attrs.get("size") or "").strip()
        if size.isdigit() and int(size):
            size_bytes = int(size)
        link = link or (attrs.get("magneturl") or "").strip()
        if not link:
            continue
        items.append({"guid": guid, "title": title, "url": link, "size_bytes": size_bytes})

    # Atom: <feed><entry>...
    for entry in root.findall(f".//{ATOM_NS}entry"):
        title = (entry.findtext(f"{ATOM_NS}title") or "").strip()
        guid = (entry.findtext(f"{ATOM_NS}id") or title).strip()
        link = ""
        for link_el in entry.findall(f"{ATOM_NS}link"):
            rel = link_el.get("rel", "alternate")
            if rel in ("alternate", "enclosure") and link_el.get("href"):
                link = link_el.get("href").strip()
                if rel == "enclosure":
                    break
        if not link:
            continue
        items.append({"guid": guid, "title": title, "url": link, "size_bytes": None})

    return items


# --------------------------------------------------------------------------
# Web pages with torrent links, for sites that have no feed
# --------------------------------------------------------------------------

_INFOHASH_RE = re.compile(r"(?<![0-9a-z])[0-9a-f]{40}(?![0-9a-z])", re.IGNORECASE)


def looks_like_html(data: bytes) -> bool:
    start = data[:2048].lower()
    return b"<html" in start or b"<!doctype html" in start


class _LinkCollector(HTMLParser):
    """Collects (absolute url, link text) for every link on a page."""

    def __init__(self, base_url):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.links = []
        self._href = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        if tag == "base" and dict(attrs).get("href"):
            self.base_url = urljoin(self.base_url, dict(attrs)["href"])
        elif tag == "a":
            self._finish_link()  # a missing </a> must not swallow the next link
            self._href = dict(attrs).get("href")

    def handle_data(self, data):
        if self._href:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a":
            self._finish_link()

    def close(self):
        super().close()
        self._finish_link()

    def _finish_link(self):
        if self._href:
            try:
                url = urljoin(self.base_url, self._href.strip())
            except ValueError:  # malformed address
                url = None
            if url:
                self.links.append((url, " ".join("".join(self._text).split())))
        self._href = None
        self._text = []


def infohash_in(url: str):
    m = _INFOHASH_RE.search(unquote(url))
    return m.group(0).lower() if m else None


def page_links(raw_bytes, base_url):
    """Every link address on a page, made absolute."""
    collector = _LinkCollector(base_url)
    collector.feed(raw_bytes.decode("utf-8", errors="replace"))
    collector.close()
    return [url for url, _text in collector.links]


def parse_page(raw_bytes, base_url):
    """Returns the same kind of list as parse_feed(), from the links on a web
    page: magnet links, links to .torrent files, and links to pages about one
    torrent (recognised by the torrent's hash being part of the address)."""
    collector = _LinkCollector(base_url)
    collector.feed(raw_bytes.decode("utf-8", errors="replace"))
    collector.close()
    items = {}
    for url, text in collector.links:
        if is_magnet(url):
            kind = "magnet"
            title = parse_qs(urlsplit(url).query).get("dn", [""])[0] or text
            key = infohash_in(url) or url
        elif not url.lower().startswith(("http://", "https://")):
            continue
        else:
            # ".../x.torrent?key=1" or "download.php?file=x.torrent"
            parts = urlsplit(url)
            names = [unquote(parts.path.rpartition("/")[2])] + [v for vs in parse_qs(parts.query).values() for v in vs]
            filename = next((n for n in names if n.lower().endswith(".torrent")), "")
            if filename:
                kind, title, key = "torrent", filename.rpartition("/")[2][:-len(".torrent")], url
            elif infohash_in(url):
                kind, title, key = "page", text, infohash_in(url)
            else:
                continue
        known = items.get(key)
        if known is None:
            items[key] = {"guid": key, "title": title, "url": url, "size_bytes": None, "kind": kind}
            continue
        # The same torrent linked twice, e.g. its name and a magnet icon.
        if known["kind"] == "page" and kind == "magnet":
            known.update(url=url, kind=kind)
        if len(title) > len(known["title"]):
            known["title"] = title
    return [item for item in items.values() if item["title"]]


def find_download_link(raw_bytes, page_url):
    """The download link on a page about one torrent, or None. Never guesses:
    such pages often list related torrents too."""
    links = [i for i in parse_page(raw_bytes, page_url) if i["kind"] != "page"]
    wanted = infohash_in(page_url)
    if wanted:
        for url in page_links(raw_bytes, page_url):
            if not is_magnet(url) and infohash_in(url) == wanted and "download" in url.lower():
                return url
        for item in links:
            if infohash_in(item["url"]) == wanted:
                return item["url"]
    for kind in ("torrent", "magnet"):
        urls = {i["url"] for i in links if i["kind"] == kind}
        if len(urls) == 1 and not (wanted and kind == "magnet"):
            return urls.pop()
    # The hash alone is enough for a magnet link (found through DHT).
    return f"magnet:?xt=urn:btih:{wanted}" if wanted else None


def parse_internet_archive(raw_bytes):
    """Results of archive.org's search API."""
    items = []
    for doc in json.loads(raw_bytes)["response"]["docs"]:
        ident = quote(doc["identifier"])
        items.append({
            "guid": doc["identifier"],
            "title": str(doc.get("title") or doc["identifier"]),
            "url": f"https://archive.org/download/{ident}/{ident}_archive.torrent",
            "size_bytes": int(doc.get("item_size") or 0) or None,
        })
    return items


def fill_in_keywords(url, filters):
    """Sites far too big to watch as a whole are searched instead: {keywords}
    in the address becomes the include keywords of the filters that apply."""
    if "{keywords}" not in url:
        return url
    words = []
    for f in filters:
        if f.get("enabled", True):
            words += [w.replace('"', "").strip() for w in f.get("include_keywords") or []]
    words = sorted({w for w in words if w})
    if not words:
        raise ValueError("this site is searched by keyword, so it needs a filter with include keywords")
    return url.replace("{keywords}", quote(" OR ".join(f'"{w}"' for w in words), safe=""))


def parse_source(raw_bytes, url):
    """Parses a feed, or if it isn't one, a web page."""
    if urlsplit(url).hostname == "archive.org" and raw_bytes.lstrip().startswith(b"{"):
        return parse_internet_archive(raw_bytes)
    try:
        is_page = ET.fromstring(raw_bytes).tag.rpartition("}")[2].lower() == "html"
    except ET.ParseError:
        if not looks_like_html(raw_bytes):
            raise
        is_page = True
    if not is_page:
        return parse_feed(raw_bytes)
    items = parse_page(raw_bytes, url)
    if not items:
        raise ValueError(
            "this is a web page without any torrent links (is the address right, "
            "or does the site need a login?)"
        )
    return items


# --------------------------------------------------------------------------
# Generic announcement-line extractor for IRC (used when a source doesn't
# provide its own line_regex)
# --------------------------------------------------------------------------

_URL_RE = re.compile(r"(magnet:\?[^\s\x02\x03]+|https?://[^\s\x02\x03]+\.torrent(?:\?[^\s\x02\x03]*)?)")
_IRC_COLOR_RE = re.compile(r"\x03(?:\d{1,2}(?:,\d{1,2})?)?|[\x02\x0f\x16\x1d\x1f]")


def strip_irc_formatting(text):
    return _IRC_COLOR_RE.sub("", text)


def extract_release(line, line_regex=""):
    """Returns (name, url) or None. `line` is a single already-decoded IRC
    message (mIRC color/bold codes stripped)."""
    line = strip_irc_formatting(line).strip()
    if line_regex:
        try:
            m = re.search(line_regex, line)
        except re.error as e:
            log.warning("Invalid line_regex %r: %s", line_regex, e)
            m = None
        if m:
            gd = m.groupdict()
            url = gd.get("url")
            name = gd.get("name")
            if url:
                return (name or line).strip(), url.strip()
        # fall through to generic extraction if the custom regex didn't match

    m = _URL_RE.search(line)
    if not m:
        return None
    url = m.group(0)
    name = (line[: m.start()] + line[m.end():]).strip(" -:|\t")
    if not name:
        name = line
    return name, url


# --------------------------------------------------------------------------
# Watcher base
# --------------------------------------------------------------------------

class Watcher(threading.Thread):
    """Common shell for IRC/RSS watcher threads: cooperative stop flag +
    process-a-match helper that applies filters, dedupes, and hands off to
    rtorrent, logging the outcome either way."""

    def __init__(self, source, source_type, cfg_store: ConfigStore, seen: SeenStore, name=None):
        super().__init__(daemon=True, name=name or f"{source_type}:{source.get('name', '?')}")
        self.source = source
        self.source_type = source_type  # "irc" or "rss"
        self.cfg_store = cfg_store
        self.seen = seen
        self._stop_event = threading.Event()
        self._last_outcome = {}  # dedupe key -> (status, detail) last logged
        self._sizes = {}         # dedupe key -> size read from the .torrent itself

    def stop(self):
        self._stop_event.set()

    def stopped(self):
        return self._stop_event.is_set()

    def _report(self, key, name, status, detail=""):
        """Adds an activity log entry, unless it's the same outcome for the
        same item as last time. A feed serves the same items on every poll;
        repeating them would push the actual grabs out of the log."""
        if self._last_outcome.get(key) == (status, detail):
            return False
        self._last_outcome[key] = (status, detail)
        source_name = self.source.get("name", self.source.get("id", "?"))
        grab_log.add(self.source_type, source_name, name, status, detail=detail)
        return True

    # A feed's "length" is often that of the .torrent file, not the content.
    # Below this it says nothing about the content.
    MIN_BELIEVABLE_SIZE = 10 * 1024 * 1024

    def _match(self, name, size_bytes, cfg):
        """Returns (matched filter, None) or (None, why nothing matched)."""
        filters = effective_filters(self.source, cfg)
        if not filters:
            # No filters applying to this source at all means no
            # restrictions -- grab everything it sees. If you don't want a
            # source grabbing anything, disable the source itself; there's
            # no separate "on, but blocks everything" state.
            return {"name": "(no filters configured -- grabbing everything)"}, None
        filt, reasons = first_matching_filter_verbose(name, size_bytes, filters)
        return filt, "; ".join(f"{fname}: {reason}" for fname, reason in reasons)

    def handle_candidate(self, dedupe_key, name, url, size_bytes):
        cfg = self.cfg_store.get()
        source_name = self.source.get("name", self.source.get("id", "?"))

        # Best size known without downloading anything. It only serves to
        # reject early; for .torrent links the real size is checked below.
        if is_magnet(url):
            size_bytes = magnet_size(url) or size_bytes
        elif dedupe_key in self._sizes:
            size_bytes = self._sizes[dedupe_key]
        elif size_bytes is not None and size_bytes < self.MIN_BELIEVABLE_SIZE:
            size_bytes = None
        filt, why_not = self._match(name, size_bytes, cfg)
        if filt is None:
            self._report(dedupe_key, name, "filtered_out", why_not)
            return

        # Dedupe is only checked/recorded once something actually matched
        # (or, with no filters, would unconditionally match), and only
        # marked seen after a successful add below. If this ran before the
        # filter check, an item that was merely rejected once would stay
        # "seen" forever -- so loosening the filter later (e.g. while tuning
        # it) could never pick that item back up even though it never
        # actually got added.
        if dedupe_key is not None and self.seen.has(dedupe_key):
            # In a feed this just means "still listed since we grabbed it".
            if self.source_type != "rss":
                self._report(dedupe_key, name, "duplicate")
            return

        def check_disk():
            check_free_space(rpc, download_dir(), size_bytes, cfg["limits"]["min_free_gib"])

        def download_dir():
            return filt.get("download_dir") or cfg["rtorrent"].get("download_dir") or ""

        rpc = make_rpc(cfg["rtorrent"])
        token = None
        added = False
        try:
            # Checked before downloading as well, so an item that's held back
            # doesn't fetch its .torrent again on every poll.
            check_disk()
            token = grab_counter.reserve(cfg["limits"]["max_grabs_per_day"])
            data = None
            if not is_magnet(url):
                try:
                    data = download_torrent(url, cfg["user_agent"])
                    size_bytes = self._sizes[dedupe_key] = torrent_size(data)
                except MagnetRedirect as e:
                    url = e.uri
                    size_bytes = magnet_size(url) or size_bytes
                filt, why_not = self._match(name, size_bytes, cfg)
                if filt is None:
                    self._report(dedupe_key, name, "filtered_out", why_not)
                    return
                check_disk()
            add_to_rtorrent(rpc, url, data, download_dir())
            added = True
            if dedupe_key is not None:
                self.seen.mark(dedupe_key)
            detail = f"matched filter '{filt.get('name')}'"
            if size_bytes is None and (filt.get("min_size_mb") or filt.get("max_size_mb")):
                detail += " (magnet link without a size, so its size limits were not checked)"
            self._report(dedupe_key, name, "added", detail)
            log.info("[%s] Added: %s (filter: %s)", source_name, name, filt.get("name"))
        except LimitReached as e:
            retry = "retrying while it's in the feed" if self.source_type == "rss" else "not retried"
            if self._report(dedupe_key, name, "held", f"{e}; {retry}"):
                log.warning("[%s] Held back '%s': %s", source_name, name, e)
        except Exception as e:
            if self._report(dedupe_key, name, "error", str(e)):
                log.error("[%s] Failed to add '%s': %s", source_name, name, e)
        finally:
            if token is not None and not added:
                grab_counter.release(token)


# --------------------------------------------------------------------------
# IRC watcher
# --------------------------------------------------------------------------

class IrcWatcher(Watcher):
    RECONNECT_BACKOFF = [5, 15, 30, 60, 120, 300]
    STABLE_AFTER = 120  # seconds connected before the backoff starts over
    # Replies meaning we did not get into a channel.
    JOIN_ERRORS = {"403", "405", "471", "473", "474", "475", "477", "489"}

    def __init__(self, source, cfg_store, seen):
        super().__init__(source, "irc", cfg_store, seen)
        self._sock = None
        self._buf = b""
        self._welcomed = False
        self._nick = ""

    def run(self):
        attempt = 0
        while not self.stopped():
            started = time.monotonic()
            try:
                self._connect_and_loop()
            except Exception as e:
                if self.stopped():
                    break
                if time.monotonic() - started > self.STABLE_AFTER:
                    attempt = 0  # it was working; don't wait as if it never did
                delay = self.RECONNECT_BACKOFF[min(attempt, len(self.RECONNECT_BACKOFF) - 1)]
                log.warning("[irc:%s] connection error (%s); reconnecting in %ss",
                            self.source.get("name"), e, delay)
                attempt += 1
                self._close()
                self._stop_event.wait(delay)
        self._close()

    def stop(self):
        """Also ends a blocking recv(), which could otherwise keep the old
        connection (and its nick) alive for minutes next to the new one."""
        super().stop()
        sock = self._sock
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _close(self):
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _send(self, line):
        self._sock.sendall((line + "\r\n").encode("utf-8", errors="replace"))

    def _connect_and_loop(self):
        src = self.source
        # Per connection: joining before the server's welcome is refused.
        self._welcomed = False
        raw = socket.create_connection((src["server"], src["port"]), timeout=30)
        self._sock = raw  # so it gets closed if the TLS handshake fails
        if src.get("tls", True):
            ctx = ssl.create_default_context()
            if not src.get("tls_verify", True):
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            self._sock = ctx.wrap_socket(raw, server_hostname=src["server"])
        self._sock.settimeout(300)  # server should PING at least this often

        log.info("[irc:%s] connected to %s:%s", src.get("name"), src["server"], src["port"])
        if src.get("server_password"):
            self._send(f"PASS {src['server_password']}")
        self._nick = src.get("nick") or "autograb"
        self._send(f"NICK {self._nick}")
        self._send(f"USER {self._nick} 0 * :{self._nick}")

        joined = False
        self._buf = b""
        while not self.stopped():
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                raise ConnectionError("read timed out (no PING from server)")
            if not chunk:
                raise ConnectionError("connection closed by server")
            self._buf += chunk
            while b"\r\n" in self._buf:
                line, self._buf = self._buf.split(b"\r\n", 1)
                self._handle_line(line.decode("utf-8", errors="replace"), src)
                if not joined and self._welcomed:
                    self._after_welcome(src)
                    joined = True

    def _after_welcome(self, src):
        if src.get("nickserv_password"):
            self._send(f"PRIVMSG NickServ :IDENTIFY {src['nickserv_password']}")
            time.sleep(2)
        if src.get("invite_command"):
            self._send(src["invite_command"])
            time.sleep(1)
        for chan in src.get("channels") or []:
            self._send(f"JOIN {chan}")

    def _handle_line(self, line, src):
        if not line:
            return
        if line.startswith("PING"):
            self._send("PONG" + line[4:])
            return

        # 001 = RPL_WELCOME
        parts = line.split(" ", 3)
        if len(parts) >= 2 and parts[1] == "001":
            self._welcomed = True
            return
        # 433 = nick in use, e.g. our own previous connection not timed out yet
        if len(parts) >= 2 and parts[1] == "433" and not self._welcomed:
            self._nick += "_"
            log.warning("[irc:%s] nick in use; trying %s", src.get("name"), self._nick)
            self._send(f"NICK {self._nick}")
            return
        if len(parts) >= 4 and parts[1] in self.JOIN_ERRORS:
            channel, _, reason = parts[3].partition(" :")
            log.warning("[irc:%s] could not join %s: %s", src.get("name"), channel, reason)
            self._report(("join", channel), "(join channel)", "error", f"{channel}: {reason}")
            return

        # :nick!user@host PRIVMSG #channel :message text
        if " PRIVMSG " not in line:
            return
        try:
            prefix, rest = line.split(" PRIVMSG ", 1)
            target, _, text = rest.partition(" :")
        except ValueError:
            return
        if not text or not target.startswith("#"):
            return

        result = extract_release(text, src.get("line_regex", ""))
        if not result:
            return
        name, url = result
        self._sizes.clear()  # only useful for feeds, which repeat their items
        dedupe_key = "irc:" + hashlib.sha1((src["id"] + "|" + url).encode("utf-8", "replace")).hexdigest()
        self.handle_candidate(dedupe_key, name, url, size_bytes=None)


# --------------------------------------------------------------------------
# RSS watcher
# --------------------------------------------------------------------------

class RssWatcher(Watcher):
    def __init__(self, source, cfg_store, seen):
        super().__init__(source, "rss", cfg_store, seen)
        self._wake = threading.Event()

    def stop(self):
        super().stop()
        self._wake.set()

    def poll_now(self):
        self._wake.set()

    def run(self):
        src = self.source
        interval = max(30, int(src.get("poll_interval_sec", 300)))
        # small stagger so a config reload doesn't hammer every feed at once
        self._wake.wait(min(5, interval))
        while not self.stopped():
            self._wake.clear()
            try:
                self._poll_once()
                self._last_outcome.pop("feed", None)  # so a later failure is logged again
            except Exception as e:
                log.error("[rss:%s] poll failed: %s", src.get("name"), e)
                source_status.record(src["id"], error=str(e))
                self._report("feed", "(feed fetch)", "error", str(e))
            if not self.stopped():
                self._wake.wait(interval)

    def _poll_once(self):
        src = self.source
        cfg = self.cfg_store.get()
        url = fill_in_keywords(src["url"], effective_filters(src, cfg))
        req = Request(url, headers={"User-Agent": cfg["user_agent"]})
        # Generous, because Jackett asks all its sites before it answers.
        with urlopen(req, timeout=90) as resp:
            raw = resp.read()
            final_url = resp.geturl()
        items = parse_source(raw, final_url)
        source_status.record(src["id"], items=len(items))
        # Always logged (not just on error), because a feed returning zero
        # items -- wrong URL, an auth wall serving an HTML error page instead
        # of RSS, an empty category -- would otherwise be silent: nothing
        # reaches the activity log if there was nothing to filter in the
        # first place, which looks identical to "everything got rejected"
        # from the GUI's point of view.
        log.info("[rss:%s] polled feed: %d item(s) found", src.get("name"), len(items))
        if not items:
            log.warning(
                "[rss:%s] feed returned 0 items -- check the URL is correct and reachable "
                "from the server (wget/curl it there), and that it doesn't require auth "
                "this request isn't sending.", src.get("name"),
            )
        current = {
            "rss:" + hashlib.sha1((src["id"] + "|" + item["guid"]).encode("utf-8", "replace")).hexdigest(): item
            for item in items
        }
        # Forget items that dropped out of the feed, so this can't grow forever.
        self._last_outcome = {k: v for k, v in self._last_outcome.items() if k in current or k == "feed"}
        self._sizes = {k: v for k, v in self._sizes.items() if k in current}
        for dedupe_key, item in current.items():
            if self.stopped():  # settings changed; the replacement takes over
                return
            self.handle_candidate(dedupe_key, item["title"] or item["url"], item["url"], item["size_bytes"])


# --------------------------------------------------------------------------
# Source manager: (re)spawns watcher threads whenever config changes
# --------------------------------------------------------------------------

class SourceManager(threading.Thread):
    def __init__(self, cfg_store: ConfigStore, seen: SeenStore):
        super().__init__(daemon=True, name="source-manager")
        self.cfg_store = cfg_store
        self.seen = seen
        self._threads = {}   # source id -> Watcher
        self._last_version = -1
        self._stop_event = threading.Event()

    def stop(self):
        self._stop_event.set()

    def run(self):
        while not self._stop_event.is_set():
            version = self.cfg_store.version()
            if version != self._last_version:
                self._reconcile()
                self._last_version = version
            self._handle_poll_request()
            self._stop_event.wait(2)
        for w in self._threads.values():
            w.stop()

    def _handle_poll_request(self):
        """The GUI's "Refresh sites now" creates this file over SSH."""
        request = self.cfg_store.path.parent / "poll-now"
        try:
            request.unlink()
        except OSError:  # normally: there is no request
            return
        log.info("Refresh requested; checking all feeds now.")
        for w in self._threads.values():
            if isinstance(w, RssWatcher):
                w.poll_now()

    def _reconcile(self):
        cfg = self.cfg_store.get()
        wanted = {}
        for s in cfg["irc_sources"]:
            if s.get("enabled", True) and s.get("server") and s.get("channels"):
                wanted[("irc", s["id"])] = s
        for s in cfg["rss_sources"]:
            if s.get("enabled", True) and s.get("url"):
                wanted[("rss", s["id"])] = s
        source_status.keep_only({sid for kind, sid in wanted if kind == "rss"})

        # Stop/replace anything removed, disabled, or whose settings changed.
        for key in list(self._threads.keys()):
            watcher = self._threads[key]
            new_source = wanted.get(key)
            if new_source is None or new_source != watcher.source:
                log.info("Stopping %s watcher %s", key[0], key[1])
                watcher.stop()
                del self._threads[key]

        # Start anything new.
        for key, source in wanted.items():
            if key in self._threads:
                continue
            kind, _id = key
            log.info("Starting %s watcher: %s", kind, source.get("name"))
            filters = effective_filters(source, cfg)
            if not filters:
                log.info(
                    "%s source '%s' has no filters configured -- it will grab EVERYTHING "
                    "it sees, with no restrictions. Add a filter if you want to narrow "
                    "that down; disable the source instead if you want it to grab nothing.",
                    kind.upper(), source.get("name"),
                )
            elif not any(f.get("enabled", True) for f in filters):
                log.warning(
                    "%s source '%s' has filters, but all of them are disabled -- this "
                    "blocks everything (unlike having no filters at all, which grabs "
                    "everything). Enable at least one, or remove them all.",
                    kind.upper(), source.get("name"),
                )
            cls = IrcWatcher if kind == "irc" else RssWatcher
            w = cls(source, self.cfg_store, self.seen)
            w.start()
            self._threads[key] = w

    def status(self):
        return {
            f"{kind}:{sid}": {"alive": w.is_alive(), "name": w.source.get("name")}
            for (kind, sid), w in self._threads.items()
        }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def cmd_init(args):
    cfg_store = ConfigStore(args.config)
    cfg_store.replace(cfg_store.get())  # normalize + write the file if it didn't exist yet
    log_path = args.log_file or (args.config.parent / "activity.json")
    print(f"Config written to:      {args.config}")
    print(f"Activity log will be at: {log_path}")
    print()
    print("Paste these paths into the GUI's Settings -> Automation section")
    print("(the GUI reaches them over the same SSH connection it already")
    print("uses for rtorrent -- no port to open, no webserver here):")
    print(f"  Config path: {args.config}")
    print(f"  Log path:    {log_path}")
    print()
    print("Next, set rtorrent.socket_path (or host/port) in the config file,")
    print("then run: python3 rtorrent_autograb.py")


def cmd_run(args):
    setup_logging(args.verbose)
    global grab_log, grab_counter, source_status
    log_path = args.log_file or (args.config.parent / "activity.json")
    grab_log = GrabLog(log_path, cap=500)

    source_status = SourceStatus(args.config.parent / "status.json")
    grab_counter = GrabCounter(args.state.parent / "grabs.json")

    cfg_store = ConfigStore(args.config)
    seen = SeenStore(args.state, cap=cfg_store.get().get("dedupe_max", 5000))
    if args.reset_state:
        seen.clear()
        log.info("Dedupe store cleared (--reset-state) -- previously-rejected items "
                 "still present in a feed's window will be reconsidered on the next poll.")

    rt_cfg = cfg_store.get()["rtorrent"]
    try:
        make_rpc(rt_cfg).ping()
        log.info("rtorrent RPC reachable.")
    except Exception as e:
        log.warning("Could not reach rtorrent RPC yet (%s). Will keep trying "
                     "when a torrent needs to be added; fix rtorrent.socket_path "
                     "/ host+port in the config if this persists.", e)

    manager = SourceManager(cfg_store, seen)
    manager.start()

    log.info("Watching %s for changes (edit it by hand, or via the GUI's "
             "Automation dialog over SSH); no network listener is opened by "
             "this process.", cfg_store.path)
    try:
        # No webserver, so nothing to serve_forever() -- just idle the main
        # thread while the manager/watcher threads do their work, and wake
        # up periodically so Ctrl-C / signals are handled promptly.
        while True:
            time.sleep(2)
    except KeyboardInterrupt:
        log.info("Shutting down...")
    finally:
        manager.stop()



def build_arg_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG_FILE, help="Path to config.json")
    p.add_argument("--state", type=Path, default=DEFAULT_STATE_FILE, help="Path to the dedupe state file")
    p.add_argument("--log-file", type=Path, default=None,
                    help="Path to the activity/grab log JSON (default: activity.json next to --config)")
    p.add_argument("--verbose", action="store_true", help="Debug logging")
    p.add_argument("--init", action="store_true", help="Write a fresh config file, print its path, then exit")
    p.add_argument("--reset-state", action="store_true",
                    help="Clear the dedupe store on startup, so previously-rejected items "
                         "still present in a feed get a fresh look (useful right after "
                         "loosening filters, or after upgrading from a version with the "
                         "old mark-seen-before-filtering behavior)")
    return p


def main():
    args = build_arg_parser().parse_args()
    try:
        if args.init:
            setup_logging(args.verbose)
            cmd_init(args)
        else:
            cmd_run(args)
    except ConfigError as e:
        raise SystemExit(f"{e}\nFix the file (nothing was changed) and try again.")


if __name__ == "__main__":
    main()
