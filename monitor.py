#!/usr/bin/env python3
"""Read-only DVM FNE activity monitor.

Follows the dvmfne journal, keeps its own call history in SQLite, and serves
the web page plus live JSON (/api/state, /api/events, /api/heard). Standard library only.
"""
import argparse
import json
import mimetypes
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PEER = re.compile(r"^U: (\d+) \(\s*([^)]*?)\s*\) (.*)$", re.S)
START = re.compile(r"^A: \S+ \S+ (\S+) RF RF (?:(encrypted|late entry) )?(?:voice transmission )?from (\d+) to (TG )?(\d+)")
REJECT = re.compile(r"^A: \S+ \S+ (\S+) RF RF voice rejection from (\d+) to (TG )?(\d+)")
END = re.compile(r"^A: \S+ \S+ \S+ RF (?:RF )?(end of transmission|transmission lost).*?([\d.]+) seconds, BER: ([\d.]+)%")
TDU = re.compile(r"^I: (?:\S+ )?\(RF\) .*total frames: \d+, bits: (\d+),.*errors: (\d+), BER: ([\d.]+)%")
# dvmpatch has no RF side; this is a call from its MMDVM side into the FNE. Its plain "P25, call start" is
# the other direction, already logged by the site it came from.
PATCH = re.compile(r"^I: (?:\S+ ){0,2}\(HOST\) MMDVM P25, call (start|end), srcId = (\d+), dstId = (\d+)")
FNE_END = re.compile(r"Call End, peer = (\d+), .*?srcId = (\d+), ")

TDU_WINDOW = 2.0      # detailed BER line follows the end line within this time
END_GRACE = 5.0       # FNE saw the call end but the host never said so
MAX_CALL = 300.0      # give up on a talker after this long
MAX_CLIENTS = 200


class Store:
    """Call state and history. All access is under self.cond's lock."""

    def __init__(self, path, settings, names_path, first_names_path=None):
        self.cond = threading.Condition(threading.RLock())
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY, peer INTEGER, site TEXT,
              mode TEXT, src INTEGER, dst INTEGER, grp INTEGER, enc INTEGER, start REAL, end REAL,
              duration REAL, ber REAL, errors INTEGER, lost INTEGER, UNIQUE(peer, start));
            CREATE INDEX IF NOT EXISTS calls_end ON calls(end);
            CREATE TABLE IF NOT EXISTS sites (peer INTEGER PRIMARY KEY, site TEXT, contact REAL,
              heard REAL, ber_seen INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);""")
        self.settings = settings
        self.name_files = {"callsign": names_path, "name": first_names_path}
        self.name_mtimes, self.names = {}, {"callsign": {}, "name": {}}
        self.active, self.recent_end, self.sites = {}, {}, {}
        for peer, site, contact, heard, seen in self.db.execute("SELECT * FROM sites"):
            self.sites[peer] = dict(site=site, contact=contact, heard=heard, ber_seen=seen)
        self.up_since, self.running = None, False
        self.version, self.dirty = 0, False
        self.last_ts, self.read_at = 0.0, time.time()  # newest journal time, and when we read it

    def meta(self, key):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row and row[0]

    def changed(self):
        self.version += 1
        self.cond.notify_all()

    # -- journal input -------------------------------------------------------
    def feed(self, ts, message):
        with self.cond:
            self.last_ts, self.read_at = ts, time.time()
            m = PEER.match(message)
            if not m:
                e = FNE_END.search(message)
                if e:
                    call = self.active.get(int(e[1]))
                    if call and call["src"] == int(e[2]) and ts > call["start"]:
                        call["fne_end"] = ts
                return
            peer, site, text = int(m[1]), m[2], m[3]
            info = self.sites.setdefault(peer, dict(site=site, contact=ts, heard=None, ber_seen=0))
            info["site"], info["contact"], self.dirty = site, ts, True

            s = START.match(text)
            if s:
                if peer in self.active:
                    self.finish(peer, ts, lost=True)
                self.active[peer] = dict(peer=peer, site=site, mode=s[1], enc=s[2] == "encrypted",
                                         src=int(s[3]), grp=bool(s[4]), dst=int(s[5]), start=ts)
                info["heard"] = ts
                self.changed()
                return
            p = PATCH.match(text)
            if p:
                self.patch(peer, site, ts, p[1], int(p[2]), int(p[3]))
                return
            r = REJECT.match(text)
            if r:
                self.reject(peer, site, ts, r)
                return
            e = END.match(text)
            if e:
                if peer in self.active:
                    self.finish(peer, ts, lost="lost" in e[1], duration=float(e[2]), ber=float(e[3]))
                return
            t = TDU.match(text)
            if t:
                errors, ber = int(t[2]), float(t[3])
                if errors and not info["ber_seen"]:
                    info["ber_seen"] = 1
                if peer in self.active:  # sometimes logged just ahead of the end line
                    self.active[peer]["tdu"] = (ts, ber, errors)
                    return
                row, ended = self.recent_end.pop(peer, (None, 0))
                if row and ts - ended <= TDU_WINDOW:
                    self.db.execute("UPDATE calls SET ber=?, errors=? WHERE id=?", (ber, errors, row))
                    self.changed()

    def patch(self, peer, site, ts, event, src, dst):
        """Start or end of a call from dvmpatch. It reports no BER."""
        call = self.active.get(peer)
        if event == "start":
            if call:
                self.finish(peer, ts, lost=True)
            self.active[peer] = dict(peer=peer, site=site, mode="P25", enc=False, src=src, grp=True, dst=dst, start=ts)
            self.sites[peer]["heard"] = ts
            self.changed()
        elif call:
            # The start line can say 0 when the IDs were not known yet.
            call["src"], call["dst"] = src or call["src"], dst or call["dst"]
            self.finish(peer, ts, lost=False)

    def reject(self, peer, site, ts, r):
        """A key-up the site refused, such as an unknown talkgroup. Stored as a call with no duration."""
        self.db.execute("INSERT OR IGNORE INTO calls (peer,site,mode,src,dst,grp,enc,start,end,lost)"
                        " VALUES (?,?,?,?,?,?,0,?,?,0)",
                        (peer, site, r[1], int(r[2]), int(r[4]), bool(r[3]), ts, ts))
        self.sites[peer]["heard"], self.dirty = max(self.sites[peer]["heard"] or 0, ts), True
        self.changed()

    def finish(self, peer, ts, lost, duration=None, ber=None):
        c = self.active.pop(peer)
        errors = None
        if "tdu" in c and ts - c["tdu"][0] <= TDU_WINDOW:
            _, ber, errors = c["tdu"]
        if duration is None:
            duration = max(0.0, ts - c["start"])
        if ber:
            self.sites[peer]["ber_seen"] = 1
        cur = self.db.execute(
            "INSERT OR IGNORE INTO calls (peer,site,mode,src,dst,grp,enc,start,end,duration,ber,errors,lost)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (peer, c["site"], c["mode"], c["src"], c["dst"], c["grp"], c["enc"], c["start"], ts,
             duration, ber, errors, lost))
        if cur.rowcount == 1 and errors is None:
            self.recent_end[peer] = (cur.lastrowid, ts)
        self.sites[peer]["heard"] = ts
        self.changed()

    def expire(self, now):
        with self.cond:
            if now - self.read_at < 5 and now - self.last_ts > 30:
                return  # still reading old history; these calls' ends are yet to come
            for peer, c in list(self.active.items()):
                if "fne_end" in c and now - c["fne_end"] > END_GRACE:
                    self.finish(peer, c["fne_end"], lost=True)
                elif now - c["start"] > MAX_CALL:
                    self.finish(peer, now, lost=True)

    def save(self, cursor=None):
        with self.cond:
            if self.dirty:
                self.db.executemany(
                    "INSERT OR REPLACE INTO sites (peer,site,contact,heard,ber_seen) VALUES (?,?,?,?,?)",
                    [(p, s["site"], s["contact"], s["heard"], s["ber_seen"]) for p, s in self.sites.items()])
                self.dirty = False
            # Hold the cursor back while someone is talking, so a restart replays that call.
            if cursor and not self.active:
                self.db.execute("INSERT OR REPLACE INTO meta VALUES ('cursor',?)", (cursor,))
            self.db.commit()

    # -- output --------------------------------------------------------------
    def load_names(self):
        for kind, path in self.name_files.items():
            try:
                mtime = os.path.getmtime(path)
                if mtime != self.name_mtimes.get(kind):
                    with open(path) as f:
                        self.names[kind] = json.load(f)
                    self.name_mtimes[kind] = mtime
            except (OSError, TypeError, ValueError):
                pass

    def ber_ok(self, peer):
        info = self.sites.get(peer)
        return peer in self.settings.get("ber_sites", []) or bool(info and info["ber_seen"])

    def describe(self, c):
        tg = self.settings.get("talkgroups", {}).get(str(c["dst"]))
        site = self.settings.get("sites", {}).get(str(c["peer"]), {})
        return dict(peer=c["peer"], site=c["site"], site_name=site.get("name"), site_id=site.get("site_id"),
                    mode=c["mode"], src=c["src"], dst=c["dst"],
                    callsign=self.names["callsign"].get(str(c["src"])), name=self.names["name"].get(str(c["src"])),
                    group=bool(c["grp"]), tg_name=tg, encrypted=bool(c["enc"]), start=c["start"])

    def heard(self, src=None):
        """The newest 100 calls, from one radio ID if given."""
        with self.cond:
            self.load_names()
            cur = self.db.execute("SELECT * FROM calls WHERE ?1 IS NULL OR src=?1 ORDER BY end DESC LIMIT 100", (src,))
            cols = [d[0] for d in cur.description]
            heard = []
            for row in cur:
                c = dict(zip(cols, row))
                d = self.describe(c)
                d.update(id=c["id"], end=c["end"], duration=c["duration"], lost=bool(c["lost"]),
                         ber=c["ber"] if self.ber_ok(c["peer"]) else None)
                heard.append(d)
            return heard

    def state(self):
        with self.cond:
            heard = self.heard()
            radios = [dict(src=src, callsign=self.names["callsign"].get(str(src)))
                      for src, in self.db.execute("SELECT DISTINCT src FROM calls")]
            # By callsign, then the IDs that have none.
            radios.sort(key=lambda r: (r["callsign"] is None, r["callsign"] or "", r["src"]))
            sites = []
            for peer, s in self.sites.items():
                conf = self.settings.get("sites", {}).get(str(peer), {})
                last = self.db.execute("SELECT ber FROM calls WHERE peer=? AND duration IS NOT NULL"
                                       " ORDER BY start DESC LIMIT 1", (peer,)).fetchone()
                sites.append(dict(peer=peer, site=s["site"], site_name=conf.get("name"),
                                  site_id=conf.get("site_id"), contact=s["contact"], heard=s["heard"],
                                  ber=last[0] if last and self.ber_ok(peer) else None))
            talkers = sorted((self.describe(c) for c in self.active.values()), key=lambda c: -c["start"])
            page = dict(title=self.settings.get("title", "DVM FNE"), links=self.settings.get("links", []),
                        logo=bool(self.settings.get("logo")))
            return dict(version=self.version, now=time.time(), page=page,
                        fne=dict(running=self.running, up_since=self.up_since),
                        talkers=talkers, heard=heard, radios=radios,
                        sites=sorted(sites, key=lambda s: s["site"]))


def parse_entry(line):
    """One line of `journalctl -o json` -> (timestamp, cursor, message) or None."""
    try:
        e = json.loads(line)
        msg = e["MESSAGE"]
        if isinstance(msg, list):  # journald encodes non-UTF-8 messages as byte arrays
            msg = bytes(msg).decode("utf-8", "replace")
        return int(e["__REALTIME_TIMESTAMP"]) / 1e6, e.get("__CURSOR"), msg
    except (ValueError, KeyError, TypeError):
        return None


def follow(store, unit, backfill):
    """Follow the journal forever, resuming where the last run stopped."""
    while True:
        cursor = store.meta("cursor")
        where = ["--after-cursor", cursor] if cursor else ["--since", backfill]
        cmd = ["journalctl", "-u", unit, "-f", "-n", "all", "-o", "json", "--output-fields=MESSAGE"] + where
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, errors="replace")
        saved = time.time()
        for line in proc.stdout:
            entry = parse_entry(line)
            if not entry:
                continue
            ts, cursor, msg = entry
            store.feed(ts, msg)
            if time.time() - saved > 2:
                store.save(cursor)
                saved = time.time()
        proc.wait()
        print("journalctl exited (%s), restarting" % proc.returncode, file=sys.stderr, flush=True)
        store.save()
        time.sleep(3)


def housekeeping(store, unit, keep_days):
    last = pruned = 0
    while True:
        now = time.time()
        store.expire(now)
        if now - last > 15:
            last = now
            up, running = None, False
            try:
                out = subprocess.run(["systemctl", "show", unit, "--timestamp=unix", "-p",
                                      "ActiveState,ExecMainStartTimestamp"],
                                     capture_output=True, text=True, timeout=10).stdout
                props = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
                running = props.get("ActiveState") == "active"
                stamp = props.get("ExecMainStartTimestamp", "").lstrip("@")
                up = float(stamp) if stamp else None
            except (OSError, ValueError, subprocess.SubprocessError) as err:
                print("status check failed: %s" % err, file=sys.stderr, flush=True)
            with store.cond:
                if (up, running) != (store.up_since, store.running):
                    store.up_since, store.running = up, running
                    store.changed()
        if now - pruned > 3600:
            pruned = now
            with store.cond:
                store.db.execute("DELETE FROM calls WHERE end < ?", (now - keep_days * 86400,))
                store.db.commit()
        time.sleep(1)


def make_handler(store, web):
    pages = {"/": ("index.html", "text/html; charset=utf-8")}
    slots = threading.BoundedSemaphore(MAX_CLIENTS)

    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def reply(self, code, ctype, body, cache="no-store"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path, _, query = self.path.partition("?")
            try:
                if path == "/api/state":
                    self.reply(200, "application/json", json.dumps(store.state()).encode())
                elif path == "/api/heard":
                    src = re.fullmatch(r"src=(\d{1,8})", query)
                    if src:
                        self.reply(200, "application/json", json.dumps(store.heard(int(src[1]))).encode())
                    else:
                        self.reply(400, "text/plain", b"expected src=<radio ID>\n")
                elif path == "/api/events":
                    self.events()
                elif path == "/logo" and store.settings.get("logo"):
                    with open(store.settings["logo"], "rb") as f:
                        ctype = mimetypes.guess_type(store.settings["logo"])[0] or "image/png"
                        self.reply(200, ctype, f.read(), "max-age=86400")
                elif path in pages:
                    name, ctype = pages[path]
                    with open(os.path.join(web, name), "rb") as f:
                        self.reply(200, ctype, f.read())
                else:
                    self.reply(404, "text/plain", b"not found\n")
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass

        def events(self):
            if not slots.acquire(blocking=False):
                return self.reply(503, "text/plain", b"too many viewers\n")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                seen = -1
                while True:
                    with store.cond:
                        if store.version == seen:
                            store.cond.wait(15)
                        fresh = store.version != seen
                        if fresh:
                            state = store.state()
                            seen = state["version"]
                    self.wfile.write(("data: %s\n\n" % json.dumps(state)).encode() if fresh else b": ping\n\n")
                    self.wfile.flush()
                    time.sleep(0.1)  # fold bursts into one update
            finally:
                slots.release()

        def log_message(self, *args):
            pass

    return Handler


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="monitor.db")
    ap.add_argument("--settings", default=os.path.join(here, "settings.json"))
    ap.add_argument("--names", help="JSON file mapping radio ID to callsign")
    ap.add_argument("--first-names", help="JSON file mapping radio ID to first name")
    ap.add_argument("--unit", default="dvmfne")
    ap.add_argument("--backfill", default="-3d", help="history to read on first run")
    ap.add_argument("--keep-days", type=int, default=90)
    ap.add_argument("--listen", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--replay", help="load a saved `journalctl -o json` file instead of following")
    with open(ap.parse_args().settings) as f:
        settings = json.load(f)
    # Any option above can also be set in the settings file; the command line wins.
    ap.set_defaults(**{k: settings[k] for k in ("db", "names", "first_names", "unit", "backfill",
                                                "keep_days", "listen", "port") if k in settings})
    args = ap.parse_args()
    store = Store(args.db, settings, args.names, args.first_names)
    if args.replay:
        with open(args.replay) as f:
            for line in f:
                entry = parse_entry(line)
                if entry:
                    store.feed(entry[0], entry[2])
        store.save()
    else:
        threading.Thread(target=follow, args=(store, args.unit, args.backfill), daemon=True).start()
        threading.Thread(target=housekeeping, args=(store, args.unit, args.keep_days), daemon=True).start()
    server = ThreadingHTTPServer((args.listen, args.port), make_handler(store, os.path.join(here, "web")))
    server.daemon_threads = True
    print("listening on %s:%d" % (args.listen, args.port), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
