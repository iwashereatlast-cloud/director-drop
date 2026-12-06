#!/usr/bin/env python3
"""web-gui (service 4 of 4) - read-mostly Cockpit-style dashboard over services 1-3.

Panels (roadmap row 4, resynced to the post-rtt-engine stack 2026-11-10):

- **Leo's chat (live)** - what Leo sees in chat, via chat-tunnel's cursor
  seam (`get_events_since` + `wait_for_events` long-poll): whispers, guild
  chat and inspect system replies with their raw display lines, newest at
  the bottom, no hot-polling.
- **Bots** - db-search `get_online_census` table with the staleness caveat,
  Leo's own row on top (db-search `get_character`), group/raid badges from
  db-search `get_group_membership` (Leo's group auto; any toon on demand),
  and a **live** button per row that asks chat-tunnel `inspect(bot,
  "position")` (A23 - the retired rtt-engine's job, now owned by the
  tunnel).
- **Query catalog browser** - the db-search catalog, read-only execution
  with the full envelope (`queried_at`, staleness `caveat`), plus the
  chat-tunnel grammar (`describe`) as a second, display-only tab.

Write actions (deliberate, minimal): the **Leo session control** -
`POST /api/leo {"action": "start"|"stop"}` runs `systemctl --user
start|stop leo.service` (WEBGUI_LEO_UNIT), and `inspect` sends a live
read command through the tunnel. Everything else is read-only:
`send_command` is never proxied; the catalog executes only db-search's
static SELECTs. On a LAN bind all of it sits behind the login screen.

Local-only HTTP like chat-tunnel: binds 127.0.0.1 by default
(WEB_GUI_BIND - a specific address or `lan`; the wildcard 0.0.0.0 is
ALWAYS refused). Every backend call degrades to a per-panel "backend
down" state - one sibling being offline never breaks the page.

Env knobs (all optional):
  WEBGUI_PORT           8766
  WEB_GUI_BIND          127.0.0.1 (default, no login needed) - a SPECIFIC
                        address (e.g. 192.168.88.2), or `lan` to auto-resolve
                        the host's current LAN address at startup (survives
                        moving the server). The wildcard 0.0.0.0 is ALWAYS
                        refused. Any non-loopback bind requires a login
                        (WEB_GUI_USER / WEB_GUI_PASS) and prints a prominent
                        startup warning: no TLS - credentials cross the LAN
                        in cleartext. Firewall it; the SSH tunnel is the
                        recommended default (see README).
  WEB_GUI_USER          director   (login user, non-loopback binds only)
  WEB_GUI_PASS          (required for a non-loopback bind; empty = refuse)
  WEB_GUI_AUTH          auto (on for non-loopback binds) | on | off (off is
                        refused on non-loopback binds)
  WEBGUI_TUNNEL         http://127.0.0.1:8765     (chat-tunnel base URL)
  WEBGUI_DBSEARCH_SOCK  /tmp/db-search.sock       (db-search unix socket)
  WEBGUI_LEO            Leo        (the shell toon: own table row + group)
  WEBGUI_LEO_UNIT       leo.service (systemctl --user unit the Leo button
                        starts/stops)
  WEBGUI_CENSUS         i_was_here  (account prefix for the bot status table)
  WEBGUI_TIMEOUT        15          (seconds, per backend call)
  WEBGUI_WORLD_STALE    900         (worldserver heartbeat staleness, s)
  WEBGUI_STATE_POLL     300         (state keeper round, s; 0 = off)
  WEBGUI_STATE_WAIT     15          (per-bot nc ? answer wait in a round, s)
  WEBGUI_BAG_POLL       1           (background bag-sweep round, s; the GUI
                        polls /api/warnings every 1s and gets the latest
                        snapshot - every toon refreshed ~once per round)

Run: python3 web_gui.py serve
"""
import hmac
import json
import os
import random
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("WEBGUI_PORT", "8766"))
BIND = (os.environ.get("WEB_GUI_BIND") or os.environ.get("WEBGUI_ADDR")
        or "127.0.0.1")
TUNNEL = os.environ.get("WEBGUI_TUNNEL", "http://127.0.0.1:8765").rstrip("/")
DB_SOCK = os.environ.get("WEBGUI_DBSEARCH_SOCK", "/tmp/db-search.sock")
LEO = os.environ.get("WEBGUI_LEO", "Leo")
AUDIT = os.environ.get("WEBGUI_AUDIT",
                       os.path.expanduser("~/.webgui-audit.jsonl"))
POS_POLL = float(os.environ.get("WEBGUI_POS_POLL", "300"))
# the probe sweep pace (operator speed pass 2026-12-01: the old fixed
# 1s/probe made a 21-bot sweep take 21s of pure sleeping; the bot
# handles 9 whispers/s live, so the sweep paces at ~7/s - a 40-bot
# guild probe lands in ~6s)
PROBE_PACE = float(os.environ.get("WEBGUI_PROBE_PACE", "0.14"))
# how long phase 2 waits for probe answers (the real relay can take
# longer than a probe-a-time 5s window; live 2026-11-23: Edgar's answer
# was matched by the tunnel AFTER the poller had already given up)
POS_WAIT = float(os.environ.get("WEBGUI_POS_WAIT", "25"))
# the worldserver heartbeat verdict: the server rewrites its uptime row
# every ~10-15 min; older than this reads "silent". Env knob so tests do
# not inherit the 900s product default
WORLD_STALE = float(os.environ.get("WEBGUI_WORLD_STALE", "900"))
# the rolling STATE KEEPER (operator 2026-12-01: 'set it as a STATE, then
# every 5 min ping nc ? and confirm the state matches'): the desired
# state is the durable STATES registry; every STATE_POLL seconds the
# keeper re-reads nc ? on ONLINE state-bots and re-sends only what
# drifted. 0 = off.
STATE_POLL = float(os.environ.get("WEBGUI_STATE_POLL", "300"))
KEEPER_WAIT = float(os.environ.get("WEBGUI_STATE_WAIT", "15"))
# the operator's review cursor: everything since the last 'mark reviewed'
REVIEW_FILE = os.environ.get(
    "WEBGUI_REVIEW_FILE",
    os.path.expanduser("~/.webgui-last-review.json"))
# the hand-play registry, FILE-BACKED so toggles stick across restarts
# (the live set in director.HANDPLAY is process memory; without this file
# a systemd restart silently reset every toggle)
HANDPLAY_FILE = os.environ.get(
    "WEBGUI_HANDPLAY_FILE", os.path.expanduser("~/.webgui-handplay.json"))
# the last state set per toon (states are fire-and-forget whispers with no
# lease - without this registry the mission column cannot show them)
STATES_FILE = os.environ.get(
    "WEBGUI_STATES_FILE", os.path.expanduser("~/.webgui-states.json"))
LEO_UNIT = os.environ.get("WEBGUI_LEO_UNIT", "leo.service")
CENSUS = os.environ.get("WEBGUI_CENSUS", "i_was_here")
CENSUS_GUILD = os.environ.get("WEBGUI_GUILD", "Special FXc")   # guild members on ANY account appear (bank alts)
TIMEOUT = float(os.environ.get("WEBGUI_TIMEOUT", "15"))

AUTH_USER = os.environ.get("WEB_GUI_USER", "director")
AUTH_PASS = os.environ.get("WEB_GUI_PASS", "")
SESSION_TTL = float(os.environ.get("WEB_GUI_SESSION_TTL", str(12 * 3600)))
AUTH_MODE = os.environ.get("WEB_GUI_AUTH", "auto").strip().lower()

# chat-tunnel's own INSPECT_QUERIES (A23) - mirrored so a stale GUI fails
# closed (the tunnel re-validates anyway)
LIVE_QUERIES = ("state", "position", "tpos", "movement", "target", "hp",
                "strategy", "action", "values", "travel", "budget")

INTERFACE = "web-gui/2"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

# The GUI's mission forms: ONLY these order shapes are ever built (the
# client never supplies a free-form cmd); director's validate() is the
# second wall either way.
MISSION_OPS = ("raw", "maintenance", "travel", "farm", "vendor", "vendor_all", "state",
               "standdown", "online", "offline", "leave", "disband",
               "status", "farmzone", "rpg", "rawall", "rpgall")

# the grind-pool leveling guide (data/leveling-guide.json - seed data, see
# its docTruthNote: zone IDs/hotspots unverified until checked against the
# world DB). Loaded once; the leveling op only READS it.
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "..", "data", "leveling-guide.json")) as _f:
        LEVELING_GUIDE = json.load(_f)
except Exception:
    LEVELING_GUIDE = {"bands": {}, "tracks": {}}
MISSION_DEST_OPS = ("travel", "farm", "vendor")
# The bot states - nc-only, per the owner doctrine of 2026-11-12 (director
# commit 8f3cd7c): 'rpg status' is READ-ONLY on this build; every command
# goes through nc. The gather preset needs Herbalism/Mining; the idle
# preset is the stand-down and releases a farm lease via validate().
# ZONE GATHER GATES (operator 2026-11-25: "BOTH the bot and the master
# need to be in the zone where the bot has a skill level high enough to
# harvest mats"; over-skill is FINE (grey nodes pick all day), under-skill
# is a hard error). MIN = skill needed for the LOWEST-tier node/mob in
# the zone. Sources: wowpedia List-of-ore-by-zone (copper in all five
# zones -> mining 1), classic herb tables (peacebloom/silverleaf tier-1
# herbs in Elwynn/Westfall/Redridge/Duskwood; STV's lowest is
# stranglekelp 85), skinning = 5 x lowest skinnable mob level.
# Extend zone by zone - never guess a number.
ZONE_GATHER_MIN = {
    "Elwynn Forest": {"mining": 1, "herb": 1, "skinning": 1},
    "Westfall": {"mining": 1, "herb": 1, "skinning": 50},
    "Redridge Mountains": {"mining": 1, "herb": 1, "skinning": 75},
    "Duskwood": {"mining": 1, "herb": 1, "skinning": 90},
    "Stranglethorn Vale": {"mining": 1, "herb": 85, "skinning": 150},
}
GATHER_PROFS = ("mining", "herb", "skinning")
PROF_WHO = {"mining": "mining", "herb": "herbalism", "skinning": "skinning"}


# what 'nc ?' should mention when a preset has truly taken (the confirm
# half of the operator's verify loop). idle's [""] = any answered readback
# confirms (nothing-enabled is a negative state; the answer IS the proof)
PRESET_MARKERS = {
    # operator 2026-12-04: grind/quest/leveling presets removed; the rpg
    # preset's nc ? readback still shows 'grind' (its second leg)
    "rpg": ["grind"],
    "leveling": ["grind"],
    "gather": ["gather"],
    "follow": ["follow"],
    "idle": [""],
}


STATE_PRESETS = {
    # operator 2026-12-04: the standalone grind/quest/leveling presets are
    # GONE (unused) - the grind-pool leveler is the 'rpg' preset below.
    # operator 2026-12-04 (later): new rpg is RE-ENABLED for grinding - the
    # owner set RpgStatusProbWeight GoGrind=35/DoQuest=65/GoCamp=10 (rest 0),
    # so the new rpg engine drives grind/quest itself; the mod's own
    # 'grind' whisper follows as the old-engine leg
    "rpg": ("nc +new rpg", "grind"),
    # operator PROVEN sequence (live 2026-11-24, executed by hand from
    # Golbez in Westfall: 'nc +new rpg,-follow' then 'rpg do gather' =
    # she gathered the zone on her mount): engine ON, follow off, then
    # the ACTION LAUNCHER; no strategy toggles needed
    # operator 2026-12-04: gather = new rpg ON, grind OFF, follow off,
    # gather on, then the launcher 'rpg do gather'
    "gather": ("nc +new rpg,-grind,-follow,+gather", "rpg do gather"),
    # operator 2026-12-04 (re-added, tuned): leveling = new rpg ON + grind,
    # NO quest, NO gather (gather filled bags and split focus)
    "leveling": ("nc +new rpg,+grind,-follow,-gather",),
    "follow": ("nc +follow",),
    "idle": ("nc -new rpg,-grind,-quest,-gather,-follow",),
}
_DEST_RE = __import__("re").compile(r"^[A-Za-z0-9_' -]{1,40}$")

_DIRECTOR = {"mod": None}


def _director():
    """Lazy import of the mission engine (same process, shared lease file).
    The hand-play registry is reloaded from its file on first import so
    operator toggles survive restarts."""
    if _DIRECTOR["mod"] is None:
        sys.path.insert(0, REPO_ROOT)
        import director
        try:
            with open(HANDPLAY_FILE) as f:
                saved = json.load(f).get("handplay", [])
            director.HANDPLAY.clear()
            director.HANDPLAY.update(str(x).lower() for x in saved)
        except (OSError, ValueError):
            pass          # no file yet: the env defaults stand
        _DIRECTOR["mod"] = director
    return _DIRECTOR["mod"]


def _handplay_save(d):
    try:
        with open(HANDPLAY_FILE, "w") as f:
            json.dump({"handplay": sorted(d.HANDPLAY)}, f)
    except OSError:
        pass

STATES = {}


def _states_load():
    try:
        with open(STATES_FILE) as f:
            for k, v in json.load(f).items():
                STATES[str(k).lower()] = v
    except (OSError, ValueError):
        pass


def _states_save():
    try:
        with open(STATES_FILE, "w") as f:
            json.dump(STATES, f)
    except OSError:
        pass


def _ai_reset_watcher():
    """Operator invariant (2026-11-25): any 'AI was reset to defaults' seen
    in the feed must trigger a state re-assert - the reset wipes the
    strategies we set. Watch the tunnel stream; if the resetting bot has
    a state in the registry, re-run the state op (which does the NC ?
    verify loop) and audit it."""
    cur = 0
    while True:
        try:
            evs = (tunnel_call("get_events_since",
                               {"after_id": cur, "limit": 200}) or {})
            for x in evs.get("result", {}).get("events", []):
                cur = max(cur, int(x.get("id") or 0))
                if x.get("direction") != "reply":
                    continue
                txt = x.get("command") or ""
                if "ai was reset" not in txt.lower():
                    continue
                bot = str(x.get("sender") or "")
                st = (STATES.get(bot.lower()) or {}).get("state")
                if st and st in STATE_PRESETS:
                    _audit("world", "%s: AI was reset - re-asserting the "
                           "%s state (NC ? verify follows)" % (bot, st))
                    try:
                        api_mission(bot, "state", st)
                    except Exception as e:
                        _audit("world", "%s re-assert CRASHED: %s"
                               % (bot, e))
        except Exception:
            pass
        time.sleep(5)


def _state_set(bot, state):
    STATES[str(bot).lower()] = {"state": state, "ts": time.time()}
    _states_save()


def _state_clear(bot):
    STATES.pop(str(bot).lower(), None)
    _states_save()


KEEPER_STATS = {"rounds": 0, "checked": 0, "unverified": 0, "busy": 0,
                "drifted": 0, "reasserted": 0, "last_round": None,
                "last_detail": ""}


def _keeper_online(cen):
    """The online set for a keeper round: the census flag, plus any toon
    with a fresh live probe answer (the DB flag lies both ways, A5)."""
    online = set()
    for row in (cen.get("rows") or []):
        if str(row[6]) == "1":
            online.add(str(row[0]).lower())
    horizon = max(120.0, 2 * max(30.0, POS_POLL))
    now = time.time()
    with POSITIONS_LOCK:
        for name, p in POSITIONS.items():
            if now - p.get("ts", 0) < horizon:
                online.add(name.lower())
    return online


def _state_keeper():
    """The rolling verifier (operator 2026-12-01: the press SENDS, the
    keeper CONFIRMS every 5 minutes - no per-press readback ceremony).
    Per round: for every bot with a desired state that is ONLINE, ask
    nc ? (fast-fail - a bot with a live pending is left to the next
    round), compare the readback against the preset's markers, and
    re-send the preset ONLY on drift. Offline bots are never pinged."""
    while True:
        try:
            snap = {k: v for k, v in STATES.items()
                    if (v or {}).get("state") in STATE_PRESETS}
            cen = db_call("get_online_census", {"account_like": CENSUS, "guild": CENSUS_GUILD})
            online = _keeper_online(cen) if cen.get("ok") else set()
            names = {}
            for row in (cen.get("rows") or []):
                names[str(row[0]).lower()] = str(row[0])
            checked = unverified = busy = drifted = reasserted = 0
            for key, rec in sorted(snap.items()):
                if key not in online:
                    # OFFLINE = RESET TO DEFAULT (operator 2026-12-02): a
                    # bot that went offline drops its desired state - the
                    # keeper must never keep whisper-directing a dead bot
                    if key in STATES:
                        _state_clear(key)
                        _audit("keeper", "%s went offline - desired state "
                               "dropped (offline = reset to default)"
                               % key)
                    continue          # never ping an offline bot
                name = names.get(key, key.capitalize())
                r = tunnel_call("send_command",
                                {"bot": name, "cmd": "nc ?", "nowait": True})
                if not r.get("ok"):
                    busy += 1         # live pending held by someone else
                    continue
                cid = (r.get("result") or {}).get("correlation_id")
                checked += 1
                reply = None
                t0 = time.time()
                while cid and time.time() - t0 < KEEPER_WAIT:
                    rr = tunnel_call("get_reply", {"correlation_id": cid})
                    res = rr.get("result") or {}
                    rep = res.get("reply")
                    if rep:
                        reply = str(rep.get("command") or "")
                        break
                    sent = res.get("sent") or {}
                    if sent.get("status") in ("timeout", "expired"):
                        break
                    time.sleep(1)
                if reply is None:
                    unverified += 1
                    continue
                markers = PRESET_MARKERS.get(rec.get("state"), [])
                low = reply.lower()
                confirmed = True if markers == [""] \
                    else all(m in low for m in markers)
                if not confirmed:
                    drifted += 1
                    _audit("keeper", "%s drifted from %s (nc ?: %r) - "
                           "re-asserting" % (name, rec.get("state"),
                                             reply[:120]))
                    try:
                        api_mission(name, "state", rec.get("state"))
                        reasserted += 1
                    except Exception as e:
                        _audit("keeper", "%s re-assert CRASHED: %s"
                               % (name, e))
            KEEPER_STATS.update(rounds=KEEPER_STATS["rounds"] + 1,
                                checked=KEEPER_STATS["checked"] + checked,
                                unverified=KEEPER_STATS["unverified"]
                                + unverified,
                                busy=KEEPER_STATS["busy"] + busy,
                                drifted=KEEPER_STATS["drifted"] + drifted,
                                reasserted=KEEPER_STATS["reasserted"]
                                + reasserted,
                                last_round=_now(),
                                last_detail="checked %d, drifted %d, "
                                            "re-asserted %d, unverified %d, "
                                            "busy %d"
                                            % (checked, drifted, reasserted,
                                               unverified, busy))
        except Exception as e:
            print("state keeper: round failed: %r" % (e,), flush=True)
        time.sleep(max(5.0, STATE_POLL))


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _audit(action, detail):
    """Every GUI write action, appended - the operator's own trail now that
    the GUI is the steering point. Never blocks the action on failure."""
    try:
        with open(AUDIT, "a") as f:
            f.write(json.dumps({"ts": _now(), "action": action,
                                "detail": detail}) + "\n")
    except OSError:
        pass


def _unreachable(source, e):
    return {"ok": False, "source": source, "queried_at": _now(),
            "error": {"code": "unreachable",
                      "message": "%s is not answering: %s" % (source, e)}}


# ------------------------------------------------------------- backends ----
def tunnel_call(tool, args, timeout=None):
    source = "chat-tunnel"
    body = json.dumps({"tool": tool, "args": args}).encode()
    req = urllib.request.Request(TUNNEL + "/", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout or TIMEOUT) as r:
            return json.loads(r.read().decode())
    except (urllib.error.URLError, urllib.error.HTTPError, OSError,
            ValueError) as e:
        return _unreachable(source, e)


def tunnel_health():
    try:
        with urllib.request.urlopen(TUNNEL + "/health", timeout=TIMEOUT) as r:
            return json.loads(r.read().decode())
    except (urllib.error.URLError, urllib.error.HTTPError, OSError,
            ValueError) as e:
        return _unreachable("chat-tunnel", e)


def unix_call(sock_path, source, req):
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(TIMEOUT)
        s.connect(sock_path)
    except OSError as e:
        return _unreachable(source, e)
    try:
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.decode())
    except (OSError, ValueError) as e:
        return _unreachable(source, e)
    finally:
        s.close()


def db_call(tool, params):
    return unix_call(DB_SOCK, "db-search",
                     {"tool": tool, "params": params or {}})


# ------------------------------------------------------------- leo (unit) --
def leo_active():
    """systemctl --user is-active, graceful: any error reads as 'down'."""
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", LEO_UNIT],
                           capture_output=True, text=True, timeout=10)
        return r.returncode == 0 and r.stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError):
        return False


def leo_action(action):
    if action not in ("start", "stop"):
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "action must be start|stop, not %r"
                                     % (action,)}}
    try:
        r = subprocess.run(["systemctl", "--user", action, LEO_UNIT],
                           capture_output=True, text=True, timeout=30)
        ok = r.returncode == 0
        return {"ok": ok, "queried_at": _now(), "unit": LEO_UNIT,
                "action": action, "active": leo_active(),
                "error": None if ok else {
                    "code": "leo_error",
                    "message": (r.stderr or r.stdout or
                                "systemctl %s %s failed" % (action, LEO_UNIT)
                                ).strip()[:300]}}
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "queried_at": _now(), "unit": LEO_UNIT,
                "action": action, "active": False,
                "error": {"code": "leo_error", "message": str(e)}}


# ------------------------------------------------------------- handlers ----
# --- live position poller: the zone column's true current location ------
# The DB's map/zone are last-flushed NUMBERS (A5/A3 staleness); the live
# truth is chat-tunnel's inspect position reply, which carries the zone
# NAME in pipes (the same shape director's _live_position parses). A
# background thread polls each online bot every WEBGUI_POS_POLL seconds
# (default 300; 0 = off) and caches the latest answer per toon.
POS_RE = __import__("re").compile(
    r"([-\d.]+) ([-\d.]+) ([-\d.]+) (\d+) [-\d.]+ \|([^|]*)\|")
POSITIONS = {}
POSITIONS_LOCK = threading.Lock()
SWEEP_NOW = threading.Event()   # set by /api/sweep: fire a probe cycle now


def _position_loop():
    """Two phases per cycle (live fix 2026-11-23):
    1. FIRE - one paced pass, an inspect per census toon (every toon:
       the A5 flag must never hide a live bot);
    2. HARVEST - collect answers for POS_WAIT seconds, in ANY order they
       arrive. Stragglers stay pending and get their chance again next
       cycle - the old design waited ~5s per toon, serially, and the real
       relay's latency exceeded the window, abandoning matched replies."""
    pending = {}          # correlation_id -> toon (survives cycles)
    cycle = 0
    while True:
        cycle += 1
        try:
            cen = db_call("get_online_census", {"account_like": CENSUS, "guild": CENSUS_GUILD})
            if cen.get("ok"):
                now = time.time()
                with POSITIONS_LOCK:
                    pos = dict(POSITIONS)
                horizon = max(120.0, 2 * max(30.0, POS_POLL))
                for row in cen.get("rows", []):
                    name, flag = row[0], str(row[6]) == "1"
                    p = pos.get(name)
                    recently = p and now - p.get("ts", 0) < horizon
                    if not flag and not recently and p is not None:
                        # OFFLINE (flag 0, no recent probe answer, but
                        # probed at least once before): skip the probe -
                        # except a 1-in-5 discovery pass so a bot brought
                        # online out-of-band is found again. A NEVER-probed
                        # bot always gets first contact (the flag lies in
                        # both directions, A5 - live pins depend on it).
                        if cycle % 5:
                            continue
                    r = tunnel_call("inspect", {"bot": name,
                                                "query": "position"})
                    cid = ((r.get("result") or {})
                           .get("correlation_id")) if r.get("ok") else None
                    if cid:
                        pending[cid] = name
                    time.sleep(PROBE_PACE)   # pace the FIFO writes
            deadline = time.time() + max(10.0, POS_WAIT)
            while pending and time.time() < deadline:
                time.sleep(1)
                for cid in list(pending):
                    rr = tunnel_call("get_reply",
                                     {"correlation_id": cid})
                    if not rr.get("ok"):
                        del pending[cid]          # server lost it
                        continue
                    rep = (rr.get("result") or {}).get("reply")
                    if rep:
                        m = POS_RE.match((rep.get("command") or "").strip())
                        if m:
                            with POSITIONS_LOCK:
                                POSITIONS[pending[cid]] = {
                                    "x": float(m.group(1)),
                                    "y": float(m.group(2)),
                                    "map": int(m.group(4)),
                                    "zone": m.group(5).strip(),
                                    "ts": time.time()}
                        del pending[cid]
                        continue
                    sent = (rr.get("result") or {}).get("sent") or {}
                    if sent.get("status") in ("timeout", "expired"):
                        del pending[cid]
        except Exception:
            pass
        # wake immediately when /api/sweep fires, else wait out the cycle
        SWEEP_NOW.wait(max(30.0, POS_POLL))
        SWEEP_NOW.clear()


# the LEVEL TRACKER store (operator 2026-11-30: 'shows how close they
# are to leveling - 88% (88,000 of 100,000xp)'): polled from the DB by the
# background thread below. InnoDB serves committed writes from the RAM
# buffer pool instantly (CONNECTION_ASYNC = ms-level), so polling fast is
# free - 2026-12-04: default 60s -> 10s (WEBGUI_LEVEL_POLL overrides). Only
# save-batched fields (xp/level) still move on the worldserver's save tick.
LEVELS = {}
LEVEL_POLL = max(1.0, float(os.environ.get("WEBGUI_LEVEL_POLL", "10")))

def _level_tracker():
    while True:
        try:
            r = db_call("get_level_progress", {"account": CENSUS})
            if r.get("ok"):
                with POSITIONS_LOCK:      # reuse the shared lock
                    for row in r.get("rows", []):
                        LEVELS[row[0]] = {"level": row[1], "xp": row[2],
                                          "next": row[3], "pct": row[4]}
        except Exception as e:
            # never silent: the journal carries the exact error (the
            # doctor's level-tracker probe prints it on demand too)
            print("level tracker: poll failed: %r" % (e,), flush=True)
        time.sleep(LEVEL_POLL)


threading.Thread(target=_level_tracker, daemon=True).start()


# the BAG SCAN store (operator 2026-12-06: /api/warnings used to scan every
# toon synchronously inside each HTTP request - one slow db-search turn and
# the whole sweep serialized into minutes, so the bags column looked frozen.
# Now a background thread sweeps ALL toons in PARALLEL every WEBGUI_BAG_POLL
# seconds (default 1s) and /api/warnings serves the latest snapshot in O(1).
# InnoDB reads are RAM-instant (buffer pool), so a 1s cadence is free; only
# save-batched inventory rows lag on the worldserver's save tick (A3/A5).)
BAGS_LOCK = threading.Lock()
BAG_SCAN = {"bags": {}, "warnings": [], "scan_errors": [], "scanned_at": 0.0}
BAG_POLL = max(0.2, float(os.environ.get("WEBGUI_BAG_POLL", "1")))
BAG_TICK = threading.Event()   # wakeable cadence - Event.wait, NOT time.sleep
                               # (operator rule: no sleeping threads that can hang)


def _bag_sweep():
    census = db_call("get_online_census",
                     {"account_like": CENSUS, "guild": CENSUS_GUILD})
    bags, out, errs = {}, [], []
    if census.get("ok"):
        names = [r[0] for r in census.get("rows", [])]
        with ThreadPoolExecutor(max_workers=8) as ex:
            res = list(ex.map(
                lambda n: (n, db_call("get_bag_space", {"toon": n})), names))
        for name, bag in res:
            if not bag.get("ok"):
                # NEVER silent: a toon whose bags cannot be read is
                # reported, not skipped (same rule as the inline scan)
                errs.append({"toon": name,
                             "code": (bag.get("error") or {}).get("code")
                             or (bag.get("code") or "error"),
                             "message": ((bag.get("error") or {})
                                         .get("message")
                                         or "bag scan failed")})
                continue
            if bag.get("rows"):
                try:
                    cap, used, free = (int(float(x))
                                       for x in bag["rows"][0])
                except (ValueError, IndexError):
                    continue
                bags[name] = {"cap": cap, "used": used, "free": free}
                if free <= 0:
                    out.append({"toon": name, "kind": "bags_full",
                                "detail": "0/%d bag slots free - needs a "
                                          "vendor run" % cap})
                elif free <= 2:
                    out.append({"toon": name, "kind": "bags_tight",
                                "detail": "%d/%d bag slots free"
                                          % (free, cap)})
    return {"bags": bags, "warnings": out, "scan_errors": errs,
            "scanned_at": time.time()}


def _bag_scanner():
    while True:
        try:
            snap = _bag_sweep()
            with BAGS_LOCK:
                BAG_SCAN.update(snap)
        except Exception as e:
            # never silent: the journal carries the exact error
            print("bag scanner: sweep failed: %r" % (e,), flush=True)
        BAG_TICK.wait(BAG_POLL)   # Event.wait: interruptible, no hang
        BAG_TICK.clear()


threading.Thread(target=_bag_scanner, daemon=True).start()


# last send/receipt per toon, fed by api_mission: a reply-matched command
# is proof of life; the DB flag alone is only a hint (A5)
RECEIPTS = {}


def _receipt_note(bot, line, status):
    RECEIPTS[str(bot)] = {"line": str(line)[:120], "status": status,
                          "ts": time.time()}


def api_truth(census):
    """Tier 0: ONE reconciled presence state per toon. Signals, weakest to
    strongest: the DB online flag (A5 hint - boot-reset, async on login),
    a live position-probe answer (proof of life). Every gate should
    consult THIS, never the raw flag.
      live      - answered a probe within the last two poll cycles
      db_online - flag says online, no live proof yet (verify soon)
      offline   - no live proof and the flag says offline"""
    out = {}
    now = time.time()
    horizon = max(120.0, 2 * max(30.0, POS_POLL))
    with POSITIONS_LOCK:
        pos = dict(POSITIONS)
    rows = census.get("rows", []) if census.get("ok") else []
    if census.get("ok") and not any(r[0] == LEO for r in rows):
        # the account filter can exclude the shell account (Leo) - but
        # the TABLE renders his row from leo_char, so his truth is
        # injected regardless (leo_char's online = the real login flag)
        lc = db_call("get_character", {"toon": LEO})
        if lc.get("ok") and lc.get("rows"):
            c = lc["rows"][0]       # name,...,online is index 9
            rows = [r for r in rows if r[0] != LEO]
            rows.append([c[0], c[1], c[2], c[4], c[5], c[6], c[9],
                         ""])     # census shape: zone slot from c[6]
    for r in rows:
        name, flag = r[0], str(r[6]) == "1"
        if name == LEO:
            # LEO IS THE MASTER SESSION, not a bot. His liveness is the
            # session unit OR his DB flag - unlike bots, Leo is a REAL
            # client login, so his online flag is written by the genuine
            # login path and is trustworthy. Live 2026-12-01: 'Leo is
            # seen up in game, but the table shows him as down' - the
            # GUI's systemctl --user view (session bus / user scope)
            # can disagree with reality while the client runs.
            if leo_active():
                out[name] = {"state": "live",
                             "why": "the %s session is up" % LEO_UNIT}
            elif flag:
                out[name] = {"state": "live",
                             "why": "in-game: the DB flag says logged in "
                                    "(the session unit reads down - "
                                    "scope/bus mismatch or a stale unit)"}
            else:
                out[name] = {"state": "offline",
                              "why": "the %s session is down and the DB "
                                     "flag says logged out - use the Leo "
                                     "session button" % LEO_UNIT}
            continue
        p = pos.get(name)
        if p and now - p.get("ts", 0) < horizon:
            out[name] = {"state": "live", "why": "answered a position probe",
                         "zone": p.get("zone")}
        elif flag:
            out[name] = {"state": "db_online",
                         "why": "DB flag online (A5 hint), no live proof yet"}
        else:
            out[name] = {"state": "offline",
                         "why": "no live proof and the DB flag says offline"}
    return {"ok": True, "queried_at": _now(), "truth": out}


def api_positions():
    with POSITIONS_LOCK:
        return {"ok": True, "queried_at": _now(),
                "positions": {k: dict(v) for k, v in POSITIONS.items()}}


def api_sweep():
    """THE DB SWEEP (operator 2026-12-02: 'bots logged out for 3 minutes
    still show online on the website'). The DB online flag lags minutes on
    both edges (A5); the live truth is a probe answer. This fires one
    position-probe cycle over the whole census NOW instead of waiting for
    the poller's next round - the table's online column reconciles from
    those answers (live vs online(DB) vs offline)."""
    cen = db_call("get_online_census", {"account_like": CENSUS, "guild": CENSUS_GUILD})
    n = len(cen.get("rows") or []) if cen.get("ok") else 0
    SWEEP_NOW.set()
    _audit("sweep", "db sweep fired over %d census toons" % n)
    return {"ok": True, "queried_at": _now(), "toons": n,
            "note": "live probe cycle fired - the online column reconciles "
                    "from probe answers, not the stale DB flag"}


WORLD_SEEN = {"starttime": None}


def api_world_uptime():
    """The worldserver liveness signal (operator ask: 'does the web-gui
    have any way to tell if ac-worldserver is down or up'): the server
    rewrites its uptime heartbeat row every ~10-15 minutes; the verdict
    is the age of that last write. A NEW starttime = the server
    RESTARTED (detected across polls; audited once)."""
    r = db_call("get_worldserver_uptime", {})
    if not r.get("ok") or not r.get("rows"):
        # the error envelope is a STRING on some db-search paths and a
        # dict on others (live 2026-11-27, the doctor's world probe:
        # "'str' object has no attribute 'get'" - and the crash took
        # /api/overview down with it, starving the dashboard table).
        # NEVER raise here: the probe answers, whatever the envelope.
        err = r.get("error")
        msg = (err.get("message") if isinstance(err, dict) else err) \
            or "no rows"
        return {"ok": False, "state": "unknown",
                "reason": "uptime unavailable: %s" % msg}
    try:
        st, up = int(r["rows"][0][1]), int(r["rows"][0][2])
        maxp = int(r["rows"][0][3])
    except (ValueError, IndexError):
        return {"ok": False, "state": "unknown",
                "reason": "bad heartbeat row"}
    age = time.time() - (st + up)
    out = {"ok": True, "state": "up" if age <= WORLD_STALE else "silent",
           "age_s": int(age), "starttime": st, "uptime_s": up,
           "maxplayers": maxp}
    if WORLD_SEEN["starttime"] is not None and st != WORLD_SEEN["starttime"]:
        out["restarted"] = True
        _audit("world", "the worldserver RESTARTED (new starttime %d)" % st)
    WORLD_SEEN["starttime"] = st
    return out


def api_overview():
    out = {"ok": True, "interface": INTERFACE, "queried_at": _now(),
           "census_prefix": CENSUS, "leo": LEO, "leo_unit": LEO_UNIT,
           "leo_active": leo_active(),
           "leo_name": LEO,
           "tunnel": tunnel_health(),
           "leo_char": db_call("get_character", {"toon": LEO}),
           "leo_group": db_call("get_group_membership", {"toon": LEO}),
           "groups": db_call("get_all_groups", {}),
           "missions": api_missions(),
           "handplay": api_handplay(),
           "states": dict(STATES),
           "state_keeper": dict(KEEPER_STATS),
           "positions": api_positions(),
           "levels": dict(LEVELS),
           "progress": db_call("get_leveling_progress",
                               {"account": CENSUS}),
           "wallets": db_call("get_wallets", {"account": CENSUS}),
           "census": db_call("get_online_census",
                             {"account_like": CENSUS, "guild": CENSUS_GUILD})}
    tr = api_truth(out["census"])
    out["truth"] = tr["truth"]
    out["world"] = api_world_uptime()
    horizon = max(120.0, 2 * max(30.0, POS_POLL))
    freshest = max((v.get("ts", 0) for v in POSITIONS.values()), default=0)
    with POSITIONS_LOCK:
        nprobe = len(POSITIONS)
    out["live_silent"] = bool(
        POS_POLL > 0 and out.get("leo_active")
        and (nprobe == 0 or time.time() - freshest > horizon))
    return out


def _tunnel_result(resp):
    """chat-tunnel envelope -> {ok, queried_at, result|error}."""
    if resp.get("ok"):
        return {"ok": True, "queried_at": _now(), "result": resp["result"]}
    if "source" in resp:
        return resp
    return {"ok": False, "queried_at": _now(),
            "error": {"code": "tunnel_error",
                      "message": resp.get("error") or "chat-tunnel error"}}


def api_events(after_id, limit):
    return _tunnel_result(tunnel_call("get_events_since",
                                      {"after_id": after_id, "limit": limit}))


def api_events_wait(after_id, timeout, limit):
    """wait_for_events long-polls server-side for up to 25s - the proxy's
    own client timeout must OUTLIVE the poll (the frontend asks for 20s),
    or a quiet chat reads as 'timed out' (the bug this fixed)."""
    try:
        t = max(0.0, min(float(timeout or 20), 25.0))
    except (TypeError, ValueError):
        t = 20.0
    return _tunnel_result(tunnel_call(
        "wait_for_events", {"after_id": after_id, "timeout": t,
                            "limit": limit}, timeout=t + TIMEOUT))


def api_reply(cid):
    return _tunnel_result(tunnel_call("get_reply", {"correlation_id": cid}))


def api_live(bot, query):
    if not isinstance(bot, str) or not bot:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "live needs a {\"bot\": ...}"}}
    if query not in LIVE_QUERIES:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "gui_read_only",
                          "message": "web-gui live reads allowlist: %s "
                                     "(anything else routes to the owning "
                                     "service)" % ", ".join(LIVE_QUERIES)}}
    return _tunnel_result(tunnel_call("inspect", {"bot": bot, "query": query}))


def api_grammar():
    return _tunnel_result(tunnel_call("describe", {}))


def api_catalogs():
    return {"ok": True, "queried_at": _now(),
            "db_search": db_call("catalog", {})}


def api_query(tool, params):
    if not isinstance(tool, str) or not tool:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "request must be {\"tool\": ..., \"params\": {...}}"}}
    if not isinstance(params, dict):
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "params must be an object"}}
    return db_call(tool, params)


def api_missions():
    """The shared lease registry: what every bot is doing right now."""
    try:
        reg = _director().leases()
    except Exception as e:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "director_unavailable",
                          "message": "the mission engine is not loadable: %s" % e}}
    return {"ok": True, "queried_at": _now(), "missions": reg}


def api_warnings():
    """Per-toon warning flags + bag math, served from the background
    scanner's latest snapshot (see _bag_scanner - the sweep runs every
    WEBGUI_BAG_POLL seconds, default 1s, all toons in parallel, so this
    endpoint answers in O(1) and every toon is refreshed ~once a second).
    Full bags (0 free) / nearly full (<=2) - the vendor-run trigger. Bag
    rows flush with the character save, so a just-sold bot can stay flagged
    for a save tick (documented staleness, not an error)."""
    with BAGS_LOCK:
        snap = dict(BAG_SCAN)
    if not snap.get("scanned_at"):
        # first call after boot, scanner not done yet: scan inline once
        snap = _bag_sweep()
        with BAGS_LOCK:
            BAG_SCAN.update(snap)
    return {"ok": True, "queried_at": _now(), "warnings": snap["warnings"],
            "scan_errors": snap["scan_errors"], "bags": snap["bags"],
            "census_ok": True, "scanned_at": snap["scanned_at"]}


def api_audit(limit):
    """The GUI's own write-action trail (see _audit)."""
    try:
        n = max(1, min(int(limit or 50), 500))
    except (TypeError, ValueError):
        n = 50
    try:
        with open(AUDIT) as f:
            lines = f.readlines()[-n:]
    except OSError:
        lines = []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return {"ok": True, "queried_at": _now(), "entries": out}


def api_handplay():
    """The hand-play lock (director's HANDPLAY set): toons that are never
    commanded or brought online as bots. Read + toggle - the GUI's director
    instance is the mission engine, so this is the live registry."""
    try:
        d = _director()
    except Exception as e:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "director_unavailable",
                          "message": "the mission engine is not loadable: %s" % e}}
    return {"ok": True, "queried_at": _now(),
            "handplay": sorted(d.HANDPLAY)}


def api_handplay_set(toon, on):
    if not isinstance(toon, str) or not __import__("re").fullmatch(r"[A-Za-z]+", toon):
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "bad toon name %r" % (toon,)}}
    try:
        d = _director()
    except Exception as e:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "director_unavailable",
                          "message": "the mission engine is not loadable: %s" % e}}
    name = toon.strip().lower()
    if on:
        d.HANDPLAY.add(name)
    else:
        d.HANDPLAY.discard(name)
    _handplay_save(d)
    _audit("handplay", "%s %s" % ("lock" if on else "unlock", toon))
    return {"ok": True, "queried_at": _now(), "toon": toon,
            "handplay": on, "handplay_list": sorted(d.HANDPLAY)}


def _trusted_live():
    """Toons the reconciler has live-verified (Tier 0 proof of life)."""
    cen = db_call("get_online_census", {"account_like": CENSUS, "guild": CENSUS_GUILD})
    return [n for n, t in api_truth(cen).get("truth", {}).items()
            if t.get("state") == "live"]


def _review_load():
    try:
        with open(REVIEW_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _review_mark():
    """Store the 'now' cursor: the newest event id + the wall clock."""
    newest = 0
    r = tunnel_call("get_recent_events", {"limit": 1})
    if r.get("ok"):
        evs = (r.get("result") or {}).get("events") or []
        if evs:
            newest = int(evs[0].get("id") or 0)
    rv = {"ts": time.time(), "ts_str": _now(), "event_id": newest}
    try:
        with open(REVIEW_FILE, "w") as f:
            json.dump(rv, f)
    except OSError:
        pass
    return rv


def api_review():
    """The 'since your last review' digest: every GUI action (audit) and
    every tunnel event since the operator last said 'mark reviewed' - so
    nothing slips through the cracks between visits. First review (no
    file) starts from the beginning of the audit."""
    rv = _review_load()
    since = float(rv.get("ts") or 0)
    last_id = int(rv.get("event_id") or 0)
    new_actions = []
    for e in api_audit(500).get("entries", []):
        try:
            t = datetime.strptime(e.get("ts", ""),
                                  "%Y-%m-%dT%H:%M:%SZ"
                                  ).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        if t > since:
            new_actions.append(e)
    ev = api_events(str(last_id), "500")
    new_events = (ev.get("result") or {}).get("events") or []
    return {"ok": True, "queried_at": _now(),
            "since": since, "since_str": rv.get("ts_str") or "",
            "counts": {"actions": len(new_actions),
                       "events": len(new_events)},
            "new_actions": new_actions, "new_events": new_events}


def api_operator_console(payload):
    """The OPERATOR CONSOLE (ask 2026-11-27: 'a field to control Leo's
    whispers - bypass all your stuff if it's not working'). An explicit
    operator override: a '.'-command goes to Leo's session VERBATIM
    (.playerbots bot remove Ayla, .tele ...); anything else is a plain
    whisper to the named bot. No validate() rails - by design, the
    operator IS the gate - but every line is audited as operator-raw.
    Rails that stay: ONE line (no newlines), bounded length."""
    raw = str(payload.get("raw", "")).strip()
    bot = str(payload.get("bot", "")).strip()
    if not raw or "\n" in raw or "\r" in raw or len(raw) > 300:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "raw: one line, max 300 chars"}}
    if raw.startswith("."):
        r = tunnel_call("send_command", {"bot": LEO, "cmd": raw, "nowait": True})
        _audit("operator-raw", "GM: %s" % raw)
        return {"ok": bool(r.get("ok")), "queried_at": _now(),
                "kind": "gm", "line": raw,
                "result": r.get("result") or r}
    channel = str(payload.get("channel", "")).strip().lower()
    if channel in ("guild", "raid", "party", "say"):
        # LEO'S CHANNEL CONSOLE (operator 2026-11-29): raw lines to
        # guild/raid/party/say from Leo's session - order_line passes
        # '/'-commands verbatim
        prefix = {"guild": "/g ", "raid": "/raid ",
                  "party": "/p ", "say": "/s "}[channel]
        line = prefix + raw
        r = tunnel_call("send_command", {"bot": LEO, "cmd": line, "nowait": True})
        _audit("operator-raw", "channel %s: %s" % (channel, raw))
        return {"ok": bool(r.get("ok")), "queried_at": _now(),
                "kind": "channel", "channel": channel, "line": line,
                "result": r.get("result") or r}
    if not re.fullmatch(r"[A-Za-z]+", bot):
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "raw: a '.'-command goes verbatim; "
                                     "anything else needs a bot to "
                                     "whisper to"}}
    r = tunnel_call("send_command", {"bot": bot, "cmd": raw, "nowait": True})
    _audit("operator-raw", "whisper %s: %s" % (bot, raw))
    return {"ok": bool(r.get("ok")), "queried_at": _now(),
            "kind": "whisper", "bot": bot, "line": raw,
            "result": r.get("result") or r}


def api_abort():
    """THE OPERATOR ABORT (live 2026-12-01: 'the leveling/grinding state
    buttons and chat lock themselves up super quick'). Cause: a whisper
    send queues per-bot behind pendings; a bot not answering holds its
    slots up to the sweep, and each stacked click waits the full 25s
    timeout - enough stuck requests to choke the browser's connection
    pool and freeze the page. The abort sweeps the tunnel's pendings
    (stuck senders break within 0.2s) and returns the count."""
    r = tunnel_call("abort", {})
    n = ((r.get("result") or {}).get("released")
         if isinstance(r.get("result"), dict) else None)
    _audit("abort", "operator abort: released %s pending slots"
           % (n if n is not None else "?"))
    return {"ok": bool(r.get("ok")), "queried_at": _now(),
            "released": n, "result": r.get("result") or r}


def api_doctor():
    """One sweep of every subsystem the dashboard depends on, each timed,
    each PASS/FAIL with its real error string - the operator pastes ONE
    block instead of spelunking a browser console (live 2026-11-23:
    'bags not populating' took four rounds of remote-controlled
    evidence gathering; never again - the GUI diagnoses itself)."""
    rows = []

    def probe(name, fn):
        t0 = time.time()
        try:
            detail = fn()
            rows.append({"name": name, "ok": True,
                         "ms": int((time.time() - t0) * 1000),
                         "detail": str(detail)[:200]})
        except Exception as e:
            rows.append({"name": name, "ok": False,
                         "ms": int((time.time() - t0) * 1000),
                         "detail": str(e)[:200]})

    def _census():
        r = db_call("get_online_census", {"account_like": CENSUS, "guild": CENSUS_GUILD})
        if not r.get("ok"):
            raise RuntimeError(json.dumps(r)[:160])
        return "%d toon rows" % len(r.get("rows", []))

    probe("db-search census", _census)

    def _bags():
        r = db_call("get_online_census", {"account_like": CENSUS, "guild": CENSUS_GUILD})
        if not r.get("ok"):
            raise RuntimeError("census unavailable")
        bad, seen = [], 0
        names = {}
        for row in r.get("rows", []):
            names[row[0]] = True
        wf = api_warnings()
        for name in list(names)[:100]:
            seen += 1
            b = (wf.get("bags") or {}).get(name)
            if b is None:
                bad.append(name)
        if bad:
            raise RuntimeError("no bag data for: %s" % ", ".join(bad[:8])
                               + (" (+%d more)" % (len(bad) - 8)
                                  if len(bad) > 8 else ""))
        return "%d toons, all scanned" % seen

    probe("bag scan (per toon)", _bags)

    def _lvls():
        r = db_call("get_level_progress", {"account": CENSUS})
        if not r.get("ok"):
            err = r.get("error")
            if isinstance(err, dict):
                msg = "%s: %s" % (err.get("code", "error"),
                                  err.get("message", ""))
            else:
                msg = str(err)      # the STRING envelope - never .get it
            raise RuntimeError("get_level_progress failed: %s"
                               % msg[:200])
        online = [row for row in r.get("rows", []) if str(row[5]) == "1"]
        return "%d rows, %d online, top: %s" % (
            len(r.get("rows", [])), len(online),
            ", ".join("%s %s%%" % (row[0], row[4])
                      for row in r.get("rows", [])[:3]))
    probe("level tracker (lvl%)", _lvls)

    def _prog():
        r = db_call("get_leveling_progress", {"account": CENSUS})
        if not r.get("ok"):
            raise RuntimeError(json.dumps(r.get("error") or r)[:160])
        return "%d toon rows" % len(r.get("rows", []))

    probe("leveling progress (xp/hr)", _prog)

    def _wallets():
        r = db_call("get_wallets", {"account": CENSUS})
        if not r.get("ok"):
            raise RuntimeError(json.dumps(r.get("error") or r)[:160])
        return "%d wallets" % len(r.get("rows", []))

    probe("wallets (gold)", _wallets)

    def _tunnel():
        r = tunnel_health()
        if not r.get("ok"):
            raise RuntimeError(json.dumps(r)[:160])
        return "healthy"

    def _world():
        r = api_world_uptime()
        if not r.get("ok") or r.get("state") != "up":
            raise RuntimeError(json.dumps(r)[:160])
        return "up %dm, heartbeat fresh" % (r.get("uptime_s", 0) // 60)

    probe("worldserver heartbeat", _world)

    probe("chat-tunnel", _tunnel)

    def _engine():
        r = api_missions()
        if not r.get("ok"):
            raise RuntimeError(json.dumps(r.get("error") or r)[:160])
        return "%d active leases" % len(r.get("missions", {}))

    probe("mission engine (leases)", _engine)

    text = "director-drop doctor %s\n" % _now()
    for r in rows:
        text += "%s  %-28s %5dms  %s\n" % (
            "PASS" if r["ok"] else "FAIL", r["name"], r["ms"], r["detail"])
    return {"ok": True, "queried_at": _now(), "rows": rows, "text": text}



_SIMPLE_CMDS = {"leave": "leave", "maintenance": "maintenance",
                "online": "bot add",
                "standdown": "nc -new rpg,-grind,-quest,-gather,-follow"}


def _op_vendor_here(bot, d):
    # LOCATIONLESS SELL (operator 2026-11-25 + mod-playerbots docs:
    # 'sell [ITEM LINK]' - the bot sells to the NEAREST vendor; no
    # town, no teleport). A picked destination keeps the old
    # town-teleport vendor RUN; NO destination = 's vendor' right
    # where the bot stands, with the sell evidence in the feed.
    r = d.submit_orders([{"bot": bot, "cmd": "s vendor"}],
                        master=LEO, trusted=_trusted_live())
    sold = d._watch_reply(bot, 4)
    ok = bool(r) and r[0].get("status") in ("started", "sent")
    _audit("mission", "%s vendor-here -> %s; answered: %s"
           % (bot, r[0].get("status") if r else "no result",
              (sold or "nothing")[:100]))
    return {"ok": ok, "queried_at": _now(),
            "result": r[0] if r else
            {"status": "failed", "detail": "no result"},
            "results": r,
            "evidence": (sold or "")[:200]}


def _op_status(bot, d):
    # the readback op (operator ask: 'a function that does rpg status
    # so i can see what the bots are doing'): one toon, or the whole
    # flag-online census. A READ via the read-only command - never an
    # order; ask_bot bypasses validate() by design. Defensive: an ask
    # failure must answer the request, never kill the handler.
    try:
        if bot == "ALL":
            cen = db_call("get_online_census", {"account_like": CENSUS, "guild": CENSUS_GUILD})
            names = [r[0] for r in (cen.get("rows") or [])
                     if str(r[6]) == "1"]
            got = d.ask_all_bots(names, "rpg status", nowait=True)
            answers = [{"bot": n,
                        "status": "answered" if got.get(n) else "no answer",
                        "detail": got.get(n) or ""} for n in names]
            ok = any(x["status"] == "answered" for x in answers)
            _audit("mission", "ALL status sweep -> %d answered of %d"
                   % (sum(1 for x in answers
                          if x["status"] == "answered"), len(answers)))
            return {"ok": ok, "queried_at": _now(), "results": answers,
                    "result": answers[0] if answers else
                    {"status": "failed",
                     "detail": "no online census toons"}}
        a = d.ask_bot(bot, "rpg status", nowait=True)
    except Exception as e:
        _audit("mission", "%s status -> ASK CRASHED: %s" % (bot, e))
        return {"ok": False, "queried_at": _now(),
                "result": {"bot": bot, "status": "error",
                           "detail": "the ask crashed: %s" % e},
                "results": [{"bot": bot, "status": "error",
                             "detail": str(e)}]}
    _audit("mission", "%s status -> %s" % (bot, a or "no answer"))
    return {"ok": a is not None, "queried_at": _now(),
            "result": {"bot": bot,
                       "status": "answered" if a else "no answer",
                       "detail": a or ""},
            "results": [{"bot": bot,
                         "status": "answered" if a else "no answer",
                         "detail": a or ""}]}


def _op_farmzone(bot, dest, d):
    # the operator's farm flow (2026-11-25): read the bot's skill via
    # 'who <prof>', check the zone's lowest-tier requirement, only
    # then run the summon-anchored mission. UNDER-SKILL IS A HARD
    # ERROR - never a silent zone swap (operator: "fails silently and
    # positively just buries the errors").
    parts = (dest or "").split("|")
    zname = (parts[0] or "").strip()
    prof = (parts[1] or "").strip().lower() if len(parts) > 1 else ""
    if prof not in GATHER_PROFS:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "farmzone needs a profession: "
                                     "mining, herb or skinning"}}
    zrow = None
    for z, mins in ZONE_GATHER_MIN.items():
        if z.lower().replace(" ", "") == zname.lower().replace(" ", ""):
            zrow, zname = mins, z
            break
    if zrow is None:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "farmzone: no gather table for %r "
                                     "yet (zones: %s)"
                                     % (zname, ", ".join(ZONE_GATHER_MIN))}}
    need = zrow[prof]
    reply = d.ask_bot(bot, "who %s" % PROF_WHO[prof], wait=4)
    if reply is None:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "readback",
                          "message": "Error: %s did not answer 'who "
                                     "%s' - the skill gate cannot run; "
                                     "no farm started"
                                     % (bot, PROF_WHO[prof])}}
    m = re.search(r"(\d+)", reply)
    if m is None:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "readback",
                          "message": "Error: %s answered 'who %s' with "
                                     "%r - no skill number found; no "
                                     "farm started"
                                     % (bot, PROF_WHO[prof],
                                        reply[:120])}}
    skill = int(m.group(1))
    if skill < need:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "under_skilled",
                          "message": "Error: %s's %s is %d - %s needs "
                                     "%d (its lowest pickable tier); "
                                     "train up or pick another zone"
                                     % (bot, PROF_WHO[prof], skill,
                                        zname, need)}}
    _audit("mission", "%s farmzone %s (%s): skill %d >= %d - go"
           % (bot, zname, prof, skill, need))
    r = d.submit_orders([{"bot": bot, "cmd": "farmzone %s" % zname}],
                        master=LEO, trusted=_trusted_live())
    return {"ok": bool(r) and r[0].get("status") in ("started", "sent"),
            "queried_at": _now(),
            "result": r[0] if r else
            {"status": "failed", "detail": "no result"},
            "results": r,
            "gate": {"skill": skill, "min": need, "prof": prof,
                     "zone": zname}}


def _op_vendor_all(bot, dest, d):
    # every bags-full toon sells. NO DESTINATION = the locationless
    # nearest-vendor sell for each (operator 2026-11-27: "the vendor
    # run function still asks for a town" - it should not have to;
    # mod docs: sell finds the NEAREST vendor). A picked town keeps
    # the old town-teleport bulk run.
    locationless = not (isinstance(dest, str) and dest.strip())
    if not locationless and not _DEST_RE.fullmatch(dest.strip()):
        return {"ok": False, "queried_at": _now(),
            "error": {"code": "bad_request",
                      "message": "vendor_all: bad destination name"}}
    flagged = [w["toon"] for w in api_warnings().get("warnings", [])
               if w.get("kind") == "bags_full"]
    if not flagged:
        return {"ok": True, "queried_at": _now(), "results": [],
                "note": "no bags-full toons right now"}
    orders = [{"bot": t, "cmd": "vendor %s" % dest.strip()}
              for t in flagged]
    results = d.submit_orders(orders, master=LEO,
                              trusted=_trusted_live(), nowait=True)
    ok = any(r.get("status") in ("started", "sent") for r in results)
    _audit("mission", "ALL vendor_all %s -> %s"
           % (dest, "; ".join("%s:%s" % (r.get("status"),
                                         (r.get("detail") or "")[:80])
                              for r in results)))
    return {"ok": ok, "queried_at": _now(),
            "result": results[0] if results else
            {"status": "failed", "detail": "no result"},
            "results": results}


def _op_state(bot, dest, d):
    preset = dest if isinstance(dest, str) else ""
    if preset not in STATE_PRESETS:
        return {"ok": False, "queried_at": _now(),
            "error": {"code": "bad_request",
                      "message": "state preset must be one of %s"
                                 % ", ".join(STATE_PRESETS)}}
    # THE OPERATOR'S ARCHITECTURE (2026-12-01, replacing the 2026-11-24
    # readback->apply->readback loop that cost 10+ seconds per press):
    # 'when a bot is issued a command set it as a STATE, then every
    # 5 min ping nc ? and confirm the state matches' - the press SENDS
    # (the whisper's reply-matching proves delivery); VERIFICATION is
    # the keeper's periodic job, not per-press ceremony.
    # multi-whisper presets are paced (back-to-back commands to the
    # same bot get dropped by the client)
    paced = []
    for c in STATE_PRESETS[preset]:
        try:
            # NO nowait here: a multi-command preset is a sequenced
            # leg - command 2 legitimately waits out command 1's
            # pending (the #181 doctrine: fast-fail is for the
            # operator's rapid-fire single whispers, not presets)
            paced.extend(d.submit_orders(
                [{"bot": bot, "cmd": c}], master=LEO,
                trusted=_trusted_live()))
        except Exception as e:
            paced.append({"bot": bot, "cmd": c, "status": "failed",
                          "detail": str(e)})
        if len(STATE_PRESETS[preset]) > 1:
            time.sleep(1)   # the per-bot queue serializes same-bot
                            # sends anyway; no reason to wait longer
    sent = bool(paced) and all(r.get("status") in ("started", "sent")
                               for r in paced)
    for r in paced:
        _receipt_note(r.get("bot", bot), r.get("detail", ""),
                      r.get("status", "unknown"))
    if sent:
        _state_set(bot, preset)
    _audit("mission", "%s state %s -> sent=%s (the keeper verifies "
           "periodically)" % (bot, preset, sent))
    detail = ("sent - the state keeper verifies it on its 5-minute "
              "rounds" if sent else
              "not sent - see the per-order results")
    return {"ok": sent, "queried_at": _now(),
            "result": {"bot": bot, "status":
                       "sent" if sent else "unconfirmed",
                       "detail": detail},
            "results": paced,
            "verify": "the state keeper verifies every 5 min "
                      "(operator 2026-12-01: the press sends; the "
                      "keeper confirms - no more per-press "
                      "readback ceremony)"}


def _op_disband(bot, d):
    # Leo's whole group, via the proven rails: a 'group remove' order
    # per current member (validate() rewrites bots to the plain
    # 'leave' whisper, humans to the GM remove, and checks live
    # membership itself)
    grp = db_call("get_group_membership", {"toon": LEO})
    members = []
    if grp.get("ok"):
        members = [r[4] for r in grp.get("rows", [])
                   if r[4] and r[4] != LEO]
    if not members:
        return {"ok": True, "queried_at": _now(), "results": [],
                "note": "%s is not in a group" % LEO}
    orders = [{"bot": m, "cmd": "group remove"} for m in members]
    # nowait: a broadcast never queue-waits behind a held slot
    # (live 2026-12-02: 40 bots x 10s queue = a 5-minute page hang;
    # at 7 whispers/s the writes themselves are ~6s - busy bots skip)
    return _submit_tail(bot, "disband", None, orders, d)


def _op_offline(bot, d):
    # master commands (.playerbots bot add/remove) - validate() checks
    # the census state itself (refuses add-if-online / remove-if-offline)
    # TRUTH OVER FLAG, offline direction (live 2026-11-27 + 2026-12-02:
    # 'take offline sends 0 orders on some bots' - the DB flag lags
    # minutes on BOTH edges, so validate's 'already offline' census
    # gate refuses removes for bots the flag wrongly shows offline).
    # The operator pressing TAKE OFFLINE is the intent - send the
    # master command directly, bypassing the census gate, audited.
    if bot != "ALL":
        line = ".playerbots bot remove %s" % bot
        r = tunnel_call("send_command", {"bot": LEO, "cmd": line,
                                         "nowait": True})
        okk = bool(r.get("ok"))
        _audit("mission", "%s offline (operator intent over the stale "
               "DB flag) -> %s"
               % (bot, (r.get("result") or {}).get("line", "?")))
        _receipt_note(bot, line, "sent" if okk else "failed")
        return {"ok": okk, "queried_at": _now(),
                "note": "sent directly - the DB flag lags; the button "
                        "press is the gate",
                "result": r.get("result") or r}
    # ALL offline = a REAL master logout (operator 2026-12-02: 'if i want
    # all the bots down, i want Leo down too, but he has to LOG OUT, not
    # just disappear - the chat command /logout'). A master logout
    # cascades every bot offline with him - one line, no per-bot removes,
    # no stale-flag skips. Bring everyone back with the Leo session button.
    if bot == "ALL":
        r = tunnel_call("send_command", {"bot": LEO, "cmd": "/logout",
                                         "nowait": True})
        okk = bool(r.get("ok"))
        _audit("mission", "ALL offline -> /logout (master logout cascades "
               "the fleet) -> %s"
               % ((r.get("result") or {}).get("line", "?")))

        def _relogin():
            # operator 2026-12-02: all-offline logs Leo OUT, waits a few
            # seconds, then logs him back IN (the session unit start) -
            # the fleet follows the master both ways. If /logout did not
            # take (Leo still active), fall back to stopping the session
            # unit - proven reliable live ("turning the leo session off
            # worked") - before bringing him back.
            time.sleep(5)
            # live 2026-12-04: the headless client does NOT execute the
            # /logout slash line (it just appears in chat) - so the session
            # stop is the PRIMARY mechanism, not a fallback; it cascades
            # every bot offline with the master (proven live)
            res = leo_action("stop")
            _audit("mission", "ALL offline: session stop (%s) -> ok=%s "
                   "(the /logout line alone does not log out the headless "
                   "client)" % (LEO_UNIT, res.get("ok")))
            time.sleep(5)
            res = leo_action("start")
            _audit("mission", "ALL offline follow-up: Leo re-login (start "
                   "%s) -> ok=%s" % (LEO_UNIT, res.get("ok")))
        threading.Thread(target=_relogin, daemon=True).start()
        return {"ok": okk, "queried_at": _now(),
                "note": "Leo is logging out (master logout takes every bot "
                        "down with him); logging him back in after ~5s",
                "result": r.get("result") or r}


def _leveling_plan(bot, track, d):
    """Pick the grind-pool band + zone for a bot on an expansion track.
    Lookup rule (pinned in tests/test_leveling_guide.py): half-open bands,
    and where ranges overlap at an expansion boundary the band with the
    HIGHEST min wins (c55_60 serves 55-57 on tbc/wotlk, o58_63 from 58)."""
    bands = LEVELING_GUIDE.get("bands", {})
    tracks = LEVELING_GUIDE.get("tracks", {})
    if track not in tracks:
        return None, "track must be one of %s" % ", ".join(sorted(tracks))
    ch = db_call("get_character", {"toon": bot})
    if not ch.get("ok") or not ch.get("rows"):
        return None, "no character row for %s" % bot
    row = ch["rows"][0]
    level = int(row[2])
    faction = (getattr(d, "RACE_FACTION", {}) or {}).get(int(row[3]), "both")
    blist = tracks[track]["bands"]
    cands = [b for b in blist
             if bands[b]["min"] <= level < bands[b]["max"]
             or (b == blist[-1] and level == bands[b]["max"])]
    if not cands:
        return None, "level %d is above the %s track cap %d" % (
            level, track, tracks[track]["levelCap"])
    band_name = max(cands, key=lambda b: bands[b]["min"])
    band = bands[band_name]
    exp_rank = {"vanilla": 0, "tbc": 1, "wotlk": 2}
    zones = [z for z in band["zones"]
             if z["faction"] in (faction, "both")
             and exp_rank.get(z.get("minExpansion", "vanilla"), 0)
             <= exp_rank[track]]
    if not zones:
        zones = band["zones"]     # fall back to the band's list, note it
    # operator 2026-12-04: RANDOM pick within the band's pool (not always
    # the first zone) - spreads the fleet so bots are not all fighting for
    # the same kills in one zone (e.g. not everyone in Redridge at 22)
    zone = random.choice(zones)
    # quest-hub tele point: band-level override by level wins (e.g. STV
    # sub-35 -> Rebel Camp, 40 -> Booty Bay), else the zone's hub
    hub = zone.get("hub")
    for ov in band.get("hub_overrides", {}).get(zone["zone"], []):
        if level <= ov.get("max", 10**9):
            hub = ov["hub"]
            break
    return {"track": track, "level": level, "faction": faction,
            "hub": hub,
            "band": band_name, "band_min": band["min"], "band_max": band["max"],
            "zone": zone["zone"], "zoneId": zone["zoneId"],
            "hotspots": zone.get("hotspots", []),
            "avoid": zone.get("avoid"),
            "note": "seed data - verify zoneId against the world DB before teleporting"}, None


def _op_rpg(bot, dest, d):
    # the grind-pool leveler front door: plan from data/leveling-guide.json
    # (level + track -> band -> faction-fit zone), set the grind state, and
    # travel only if the zone resolves to a game_tele point (never a blind
    # teleport - A28 harbor rules apply to .tele; 'travel <dest>' goes
    # through validate() like every mission)
    track = (dest or "wotlk").strip().lower()
    tr = api_truth(db_call("get_online_census", {"account_like": CENSUS, "guild": CENSUS_GUILD}))
    if (tr.get("truth") or {}).get(bot, {}).get("state") == "offline":
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "refused",
                          "message": "%s is offline - bring it online first"
                                     % bot}}
    plan, err = _leveling_plan(bot, track, d)
    if err:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request", "message": err}}
    results = []
    # operator 2026-12-04: .tele name <bot> <quest hub> - NOT go x;y to a
    # spawn centroid (that dropped bots 70ft in the air). The hub comes
    # from the guide (band level override wins, e.g. STV sub-35 -> Rebel
    # Camp). GM line sent directly from Leo's session, audited.
    if plan.get("hub"):
        line = ".tele name %s %s" % (bot, plan["hub"])
        r = tunnel_call("send_command", {"bot": LEO, "cmd": line,
                                         "nowait": True})
        _audit("mission", "%s rpg -> .tele name %s %s (%s)"
               % (bot, bot, plan["hub"], plan["zone"]))
        results.append({"bot": bot, "cmd": line,
                        "status": "sent" if r.get("ok") else "failed",
                        "detail": plan["hub"]})
        plan["hub"] = plan["hub"]
    else:
        spot = db_call("get_grind_spot", {"zoneId": plan["zoneId"],
                                          "minlevel": plan["band_min"],
                                          "maxlevel": plan["band_max"]})
        if spot.get("ok") and spot.get("rows"):
            x, y = spot["rows"][0][0], spot["rows"][0][1]
            r = d.submit_orders([{"bot": bot, "cmd": "go %s;%s" % (x, y)}],
                                master=LEO, trusted=_trusted_live(), nowait=True)
            results.extend(r)
            plan["grind_spot"] = {"x": x, "y": y}
        else:
            results.append({"bot": bot, "cmd": "travel %s" % plan["zone"],
                            "status": "no hub - walk/rpg to the zone",
                            "detail": plan["zone"]})
    st = _op_state(bot, "rpg", d)      # nc -new rpg (kill new rpg) + mod 'grind'
    _audit("mission", "%s rpg[%s] -> band %s, zone %s (lvl %d)"
           % (bot, track, plan["band"], plan["zone"], plan["level"]))
    return {"ok": True, "queried_at": _now(), "plan": plan,
            "state": st.get("result", {}), "results": results}


def _op_rawall(bot, payload, d):
    # BATCHED WHISPER: the same operator-raw line to N selected toons.
    # Same rails as the single raw op (one line, bounded length); each bot
    # gets its own tunnel send + audit entry.
    payload = payload or {}
    raw = str(payload.get("raw", "")).strip()
    bots = payload.get("bots") or []
    if not raw or "\n" in raw or "\r" in raw or len(raw) > 300:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "raw: one line, max 300 chars"}}
    bots = [b for b in bots if isinstance(b, str)
            and __import__("re").fullmatch(r"[A-Za-z]+", b) and b != LEO]
    if not bots:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request", "message": "no valid toons selected"}}
    results = []
    for b in bots:
        if raw.startswith("."):
            r = tunnel_call("send_command", {"bot": LEO, "cmd": raw, "nowait": True})
            _audit("operator-raw", "batch GM: %s" % raw)
            results.append({"bot": b, "status": "sent" if r.get("ok") else "failed",
                            "detail": raw})
        else:
            r = tunnel_call("send_command", {"bot": b, "cmd": raw, "nowait": True})
            _audit("operator-raw", "batch whisper %s: %s" % (b, raw))
            results.append({"bot": b, "status": "sent" if r.get("ok") else "failed",
                            "detail": raw})
    ok = any(r["status"] == "sent" for r in results)
    return {"ok": ok, "queried_at": _now(), "results": results}


RPGALL_JOBS = {}


def _op_rpgall(bot, dest, d):
    # FLEET GRIND (operator 2026-12-04): one button -> popup picks the track
    # (vanilla/tbc/wotlk) -> every sub-cap bot goes through the leveling
    # dance: bring online, leave party, go to the level-appropriate grind
    # spot, leveling preset (nc +new rpg,+grind,-follow,-gather), 'grind'
    # whisper, wait for the bot's 'Grinding' reply, mark done, next toon.
    # Runs in a background thread; the HTTP call returns the job at once.
    track = (dest or "wotlk").strip().lower()
    tracks = LEVELING_GUIDE.get("tracks", {})
    if track not in tracks:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "track must be one of %s" % ", ".join(sorted(tracks))}}
    cap = tracks[track]["levelCap"]
    cen = db_call("get_online_census", {"account_like": CENSUS, "guild": CENSUS_GUILD})
    handplay = {h.lower() for h in getattr(d, "HANDPLAY", ())}
    todo = []
    for r in (cen.get("rows") or []):
        n = r[0]
        if n.lower() == LEO.lower() or n.lower() in handplay:
            continue
        if int(r[2]) < cap:
            todo.append(n)
    job = {"track": track, "cap": cap, "todo": todo, "done": [], "failed": [],
           "running": True, "started": _now()}
    jid = "rpgall-%d" % int(time.time())
    RPGALL_JOBS[jid] = job

    def _run():
        for n in todo:
            try:
                tr = api_truth(db_call("get_online_census", {"account_like": CENSUS, "guild": CENSUS_GUILD}))
                st = (tr.get("truth") or {}).get(n, {}).get("state")
                if st == "offline":
                    d.submit_orders([{"bot": n, "cmd": "bot add"}],
                                    master=LEO, trusted=_trusted_live())
                    _audit("rpgall", "%s: brought online" % n)
                    time.sleep(2)
                d.submit_orders([{"bot": n, "cmd": "leave"}],
                                master=LEO, trusted=_trusted_live(), nowait=True)
                plan, err = _leveling_plan(n, track, d)
                if plan and plan.get("hub"):
                    line = ".tele name %s %s" % (n, plan["hub"])
                    tunnel_call("send_command", {"bot": LEO, "cmd": line,
                                                 "nowait": True})
                    _audit("rpgall", "%s: .tele name %s %s (%s)"
                           % (n, n, plan["hub"], plan["zone"]))
                _op_state(n, "leveling", d)     # nc +new rpg,+grind,-follow,-gather
                r = d.submit_orders([{"bot": n, "cmd": "grind"}],
                                    master=LEO, trusted=_trusted_live(), nowait=True)
                rep = d._watch_reply(n, 8) if hasattr(d, "_watch_reply") else None
                grinding = bool(rep) and "grind" in str(rep).lower()
                _audit("rpgall", "%s: grind whisper -> reply %r (%s)"
                       % (n, (rep or "")[:60], "GRINDING" if grinding else "no confirm"))
                if grinding:
                    _state_set(n, "rpg")
                    job["done"].append(n)
                else:
                    job["failed"].append(n)
            except Exception as e:
                _audit("rpgall", "%s: step failed: %s" % (n, e))
                job["failed"].append(n)
        job["running"] = False
        job["finished"] = _now()
        _audit("rpgall", "fleet grind [%s] done: %d ok, %d failed"
               % (track, len(job["done"]), len(job["failed"])))
    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "queried_at": _now(), "job": jid, "track": track,
            "cap": cap, "toons": todo}


_MISSION_HANDLERS = {"status": lambda b, o, de, p, d: _op_status(b, d),
                     "rpg": lambda b, o, de, p, d: _op_rpg(b, de, d),
                     "rawall": lambda b, o, de, p, d: _op_rawall(b, p, d),
                     "rpgall": lambda b, o, de, p, d: _op_rpgall(b, de, d),
                     "farmzone": lambda b, o, de, p, d: _op_farmzone(b, de, d),
                     "vendor_all": lambda b, o, de, p, d: _op_vendor_all(b, de, d),
                     "state": lambda b, o, de, p, d: _op_state(b, de, d),
                     "disband": lambda b, o, de, p, d: _op_disband(b, d),
                     "offline": lambda b, o, de, p, d: _op_offline(b, d)}


def _submit_tail(bot, op, dest, orders, d):
    if bot == "ALL" and op != "online":
        # OFFLINE = RESET TO DEFAULT (operator 2026-12-02): a broadcast
        # must not whisper-command bots that are offline (live: stand-down
        # lines queued for offline Barret/Umaro who had no mission).
        # 'online' is the exception - its whole job is waking offline bots.
        tr = api_truth(db_call("get_online_census", {"account_like": CENSUS, "guild": CENSUS_GUILD}))
        states = tr.get("truth") or {}
        before = len(orders)
        orders = [o for o in orders
                  if (states.get(str(o.get("bot", "")), {})
                      .get("state") != "offline")]
        _audit("mission", "ALL %s: %d of %d toons online - offline bots "
               "skipped (reset to default)" % (op, len(orders), before))
    try:
        # the manual single-whisper ops fast-fail on a busy bot
        # (live 2026-12-02: whispers queued behind the bot's live pending
        # and the press hung; inspect probes skip the queue, whispers
        # must answer instantly too - mission threads keep blocking sends)
        results = d.submit_orders(orders, master=LEO,
                                  trusted=_trusted_live(), nowait=True)
    except Exception as e:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "director_error",
                          "message": "submitting the order failed: %s" % e}}
    all_ok = bool(results) and all(r.get("status") in ("started", "sent")
                                   for r in results)
    any_ok = any(r.get("status") in ("started", "sent") for r in results)
    # a fleet order (bot=ALL) is ok if ANY landed (per-bot skips like
    # already-online are expected in a broadcast)
    ok = all_ok if bot != "ALL" else any_ok
    for r in results:
        _receipt_note(r.get("bot", bot), r.get("detail", ""),
                      r.get("status", "unknown"))
    if ok:
        if op == "state" and isinstance(dest, str) and dest in STATE_PRESETS:
            _state_set(bot, dest)
        elif op == "maintenance":
            # the per-bot MAINTENANCE command (operator 2026-12-01:
            # 'add a per bot maintenance command' - mod-playerbots
            # wiki: whisper 'maintenance' -> the bot runs its upkeep:
            # repair gear, sell/destroy junk, buy reagents/ammo)
            pass
        elif op == "standdown":
            for r in results:
                if r.get("status") == "sent":
                    _state_set(r.get("bot", bot), "idle")
        elif op in MISSION_DEST_OPS:
            _state_clear(bot)
    _audit("mission", "%s %s %s -> %s" % (bot, op, dest or "",
           "; ".join("%s:%s" % (r.get("status"), (r.get("detail") or "")[:80])
                     for r in results)))
    return {"ok": ok, "queried_at": _now(),
            "result": results[0] if results else
            {"status": "failed", "detail": "no result"},
            "results": results}



def api_mission(bot, op, dest, payload=None):
    """Submit ONE mission order through director's rails (submit_orders).
    The GUI only builds the five templated shapes; validate() re-checks
    everything (destination resolution, census, lease, whitelist)."""
    if op not in MISSION_OPS:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "op must be one of %s" %
                                     ", ".join(MISSION_OPS)}}
    if op == "raw":
        # the operator console: no bot required (a '.'-command is Leo's
        # own line); the operator console applies its own rails
        return api_operator_console(payload or {})
    if bot == LEO and op in ("online", "offline", "leave",
                            "standdown", "state"):
        # LEO IS THE MASTER SESSION (live 2026-11-29: 'its showing leo as
        # offline, but not letting me bring him online - whats fighting
        # itself?'). Nothing fights: 'bot add' cannot add the master to
        # himself. His on/off IS the session unit.
        _audit("mission", "refused %s for %s (the master session is not "
               "a bot)" % (op, bot))
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "refused",
                          "message": "%s is the master session, not a "
                                     "bot - his on/off is the Leo "
                                     "session button (systemctl --user "
                                     "%s %s)" % (bot,
                                                 "start" if op == "online"
                                                 else "stop", LEO_UNIT)}}
    if not isinstance(bot, str) or not __import__("re").fullmatch(r"[A-Za-z]+", bot):
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "bad toon name %r" % (bot,)}}
    try:
        d = _director()
    except Exception as e:
        return {"ok": False, "queried_at": _now(),
                "error": {"code": "director_unavailable",
                          "message": "the mission engine is not loadable: %s" % e}}
    if op == "vendor" and not (dest or "").strip():
        return _op_vendor_here(bot, d)
    if op in MISSION_DEST_OPS and bot != "ALL":
        # Tier 1 (strict for missions): a mission costs a lease, a
        # teleport and minutes - never spend it on a toon with neither
        # live proof nor an online flag. Whispers stay permissive.
        tr = api_truth(db_call("get_online_census",
                               {"account_like": CENSUS}))
        state = (tr.get("truth") or {}).get(bot, {}).get("state", "offline")
        if state == "offline":
            _audit("mission", "%s %s %s -> refused (Tier 1: no live proof "
                   "and the DB flag says offline)" % (bot, op, dest or ""))
            return {"ok": False, "queried_at": _now(),
                "error": {"code": "refused",
                          "message": "%s never answered a live probe and "
                          "the DB flag says offline - missions are "
                          "refused until the bot is verified (Tier 1)"
                          % bot}}
    handler = _MISSION_HANDLERS.get(op)
    if handler is not None:
        return handler(bot, op, dest, payload, d)
    handler = _MISSION_HANDLERS.get(op)
    if handler is not None:
        return handler(bot, op, dest, payload, d)
    # order-building ops fall through to the shared submit tail
    if op in MISSION_DEST_OPS:
        if not isinstance(dest, str) or not _DEST_RE.fullmatch(dest.strip()):
            return {"ok": False, "queried_at": _now(),
                "error": {"code": "bad_request",
                          "message": "%s needs a destination name (letters, "
                                     "digits, spaces, max 40)" % op}}
        orders = [{"bot": bot, "cmd": "%s %s" % (op, dest.strip())}]
    else:
        # leave / maintenance / online / standdown: one templated whisper
        orders = [{"bot": bot, "cmd": _SIMPLE_CMDS[op]}]
    return _submit_tail(bot, op, dest, orders, d)


# ------------------------------------------------------------------ page ----
LOGIN_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>director-drop web-gui - login</title>
<style>
body{margin:0;background:#15171d;color:#d8dce4;font:14px/1.5 system-ui,sans-serif;
display:flex;align-items:center;justify-content:center;min-height:100vh}
form{background:#1d2027;border:1px solid #2a2e38;border-radius:8px;padding:24px;width:300px}
h1{font-size:16px;margin:0 0 14px}label{display:block;margin:8px 0 3px;color:#8b93a3;font-size:12px}
input{width:100%;box-sizing:border-box;background:#15171d;color:#d8dce4;
border:1px solid #2a2e38;border-radius:5px;padding:6px 8px;font-size:13px}
button{margin-top:14px;width:100%;background:#3b82c4;color:#fff;border:none;
border-radius:5px;padding:8px;font-size:13px;cursor:pointer}
.err{color:#d05b5b;font-size:12px;min-height:16px;margin-top:8px}
</style></head><body>
<form id="f">
  <h1>director-drop web-gui</h1>
  <label>user</label><input id="u" autocomplete="username">
  <label>password</label><input id="p" type="password" autocomplete="current-password">
  <button type="submit">log in</button>
  <div class="err" id="e"></div>
</form>
<script>
document.getElementById('f').onsubmit=async(e)=>{
  e.preventDefault();
  const r=await fetch('/login',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({user:u.value,pass:p.value})});
  if(r.ok){location.href='/';return}
  document.getElementById('e').textContent='login failed';
};</script>
</body></html>"""

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>director-drop web-gui</title>
<style>
:root{--bg:#15171d;--panel:#1d2027;--line:#2a2e38;--fg:#d8dce4;--dim:#8b93a3;
--acc:#3b82c4;--ok:#4caf78;--warn:#d9a441;--err:#d05b5b;--mono:13px/1.45 ui-monospace,Menlo,Consolas,monospace}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
header{display:flex;flex-wrap:wrap;gap:12px;align-items:center;padding:14px 20px;border-bottom:1px solid var(--line)}
header h1{font-size:17px;margin:0}
header .sub{color:var(--dim);font-size:12px}
.chips{display:flex;gap:8px;margin-left:auto;flex-wrap:wrap;align-items:center}
.chip{padding:3px 10px;border-radius:12px;font-size:12px;border:1px solid var(--line);color:var(--dim)}
.chip.up{color:var(--ok);border-color:var(--ok)}
.chip.down{color:var(--err);border-color:var(--err)}
.chip button{margin-left:8px;padding:1px 8px;font-size:11px}
main{display:grid;grid-template-columns:1fr 1fr;gap:14px;padding:14px 20px;max-width:1500px;margin:0 auto}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px 14px;min-width:0}
.panel h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--dim);margin:0 0 8px}
.panel .note{color:var(--dim);font-size:12px;margin:0 0 8px}
#panel-bots{grid-column:1/-1}
table{width:100%;border-collapse:collapse;font-size:13px}
th{color:var(--dim);text-align:left;font-weight:500;border-bottom:1px solid var(--line);padding:4px 8px;white-space:nowrap}
td{border-bottom:1px solid var(--line);padding:4px 8px;white-space:nowrap}
tr:last-child td{border-bottom:none}
.on{color:var(--ok)}.off{color:var(--dim)}
.badge{display:inline-block;padding:0 6px;border-radius:9px;font-size:11px;margin-right:4px}
.badge.pending{background:#3a3320;color:var(--warn)}
.badge.replied{background:#1d3325;color:var(--ok)}
.badge.timeout{background:#38201f;color:var(--err)}
.badge.raid{background:#2a2f45;color:#9db4ee}
.badge.party{background:#1d3325;color:var(--ok)}
.badge.sys{background:#33302a;color:var(--warn)}
.dir-sent{color:var(--acc)}.dir-reply{color:var(--ok)}
#feed{font:var(--mono);max-height:420px;overflow-y:auto}
#feed .ev{padding:2px 0;border-bottom:1px dotted var(--line);word-break:break-all}
#feed .ev .raw{color:var(--dim)}
button{background:var(--acc);color:#fff;border:none;border-radius:5px;padding:3px 9px;font-size:12px;cursor:pointer}
button:hover{filter:brightness(1.15)}
button:disabled{background:var(--line);color:var(--dim);cursor:default}
button.warn{background:var(--warn)}
select,input{background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:5px;padding:3px 7px;font-size:13px}
pre{font:var(--mono);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:8px;overflow:auto;max-height:260px;margin:8px 0 0}
.cat-cols{display:grid;grid-template-columns:220px 1fr;gap:10px}
.tools{max-height:300px;overflow-y:auto}
.tools button{display:block;width:100%;text-align:left;background:transparent;border:1px solid transparent;color:var(--fg);padding:4px 8px;margin:1px 0}
.tools button.sel{background:var(--bg);border-color:var(--line);color:var(--acc)}
.caveat{color:var(--warn);font-size:12px;margin:6px 0}
.err{color:var(--err)}
.tabs{display:flex;gap:6px;margin-bottom:8px}
.tabs button{background:transparent;border:1px solid var(--line);color:var(--dim)}
.tabs button.sel{color:var(--acc);border-color:var(--acc)}
.live{color:var(--acc);font-size:12px}
@media(max-width:1000px){main{grid-template-columns:1fr}}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.65);display:flex;
align-items:center;justify-content:center;z-index:20}
.modal .box{background:var(--panel);border:1px solid var(--line);
border-radius:8px;padding:16px;width:680px;max-width:95vw;max-height:88vh;overflow:auto}
.modal h3{margin:0 0 4px;font-size:16px;color:var(--acc)}
.modal .meta{color:var(--dim);font-size:12px;margin-bottom:10px}
.modal .sect{margin-top:12px;padding-top:8px;border-top:1px solid var(--line)}
.modal .sect b{display:block;font-size:11px;text-transform:uppercase;
.batch-cols{display:flex;gap:14px;align-items:flex-start}
#batch-modal .box{max-width:900px}
#batch-fired div{padding:1px 0}
letter-spacing:.06em;color:var(--dim);margin-bottom:6px}
</style></head><body>
<header>
  <h1>director-drop</h1><span class="sub">web-gui/2 &middot; read-mostly</span>
  <div class="chips">
    <span class="chip" id="chip-tunnel">chat-tunnel ?</span>
    <span class="chip" id="chip-db">db-search ?</span>
    <span class="chip" id="chip-leo">Leo session ?</span>
  <button id="abort-btn" class="warn"
    style="margin-left:8px;padding:2px 10px">ABORT</button>
  <span id="abort-out" class="note"></span>
    <span class="chip" id="chip-gold">gold ?</span>
    <span class="chip" id="chip-world">world ?</span>
    <span class="chip" id="chip-refresh">updated ?</span>
    <button id="fleet-online" class="warn">all online</button>
    <button id="fleet-offline" class="warn">all offline</button>
    <button id="disband" class="warn">disband party</button>
    <button id="status-sweep" class="warn">status sweep</button>
    <button id="db-sweep" class="warn">db sweep</button>
    <button id="panic" style="background:var(--err)">STAND DOWN ALL</button>
  </div>
</header>
<main>
  <section class="panel" id="panel-bots">
    <h2>Bots &mdash; census + groups + missions</h2>
    <p class="note">DB rows are last-flushed values (A3/A5 staleness). &ldquo;live&rdquo; asks chat-tunnel <code>inspect</code> for the position right now (offline truth is db-search). The group badge is Leo's group; &ldquo;group&rdquo; checks any toon's own party/raid. <b>Click a toon's name to give them a mission.</b></p>
    <div id="batch-bar" style="margin:4px 0;display:flex;gap:6px;align-items:center;flex-wrap:wrap">
  <b>selected:</b> <span id="batch-count">0</span>
  <button id="batch-cmd" class="warn">command selected&hellip;</button>
  <select id="rpgall-track"><option value="wotlk">rpg all: wotlk (&lt;80)</option><option value="tbc">rpg all: tbc (&lt;70)</option><option value="vanilla">rpg all: vanilla (&lt;60)</option></select>
  <button id="rpgall-go" class="warn">RPG ALL (fleet grind)</button>
  <span id="batch-out" class="note"></span>
</div>
<table id="bots"><thead><tr>
      <th><input type="checkbox" id="sel-all" title="select all"></th><th id="h-toon">toon</th><th id="h-account">account</th><th id="h-lvl">lvl</th><th id="h-class">class</th><th id="h-zone">zone</th><th id="h-online">online (DB)</th><th id="h-guild">guild</th><th id="h-group">group</th><th id="h-mission">mission</th><th id="h-xphr">xp/hr</th><th id="h-lvlpct">lvl%</th><th id="h-gold">gold</th><th id="h-bags">bags</th><th></th>
    </tr></thead><tbody></tbody></table>
    <div id="warnings" style="margin:6px 0"></div>
    <div id="toon-modal" class="modal" style="display:none"><div class="box" id="toon-modal-box"></div></div>
    <div id="batch-modal" class="modal" style="display:none"><div class="box" id="batch-modal-box"></div></div>
    <p class="note" id="bots-note"></p>
  </section>
  <section class="panel" id="panel-feed">
    <h2>Leo's chat &mdash; live (chat-tunnel cursor)</h2>
    <p class="note">whispers, guild chat and inspect system replies exactly as Leo sees them; long-polled, newest at the bottom</p>
    <div id="feed"></div>
  <p class="note" style="margin:2px 0"><label><input type="checkbox"
    id="feed-probes" style="vertical-align:middle"> show probe traffic
    (position-poll machinery)</label></p>
  </section>
  <section class="panel" id="panel-catalog">
    <h2>Query catalog browser</h2>
    <div class="tabs">
      <button id="tab-db" class="sel">db-search</button>
      <button id="tab-grammar">tunnel grammar</button>
      <button id="tab-audit">action log</button>
      <button id="tab-doctor">doctor</button>
    </div>
    <div class="cat-cols" id="cat-wrap">
      <div class="tools" id="tools"></div>
      <div id="tool-detail"><p class="note">pick a tool</p></div>
    </div>
    <div id="grammar-wrap" style="display:none"><pre id="grammar-out">...</pre></div>
    <div id="audit-wrap" style="display:none"><pre id="audit-out">...</pre></div>
    <div id="doctor-wrap" style="display:none"><pre id="doctor-out">...</pre></div>
  </section>
</main>
<script>
const $=(id)=>document.getElementById(id);
const esc=(s)=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function chip(id, up, txt, btn){const e=$('chip-'+id);e.className='chip '+(up?'up':'down');e.innerHTML=esc(txt)+(btn?' <button class="'+(up?'warn':'')+'" id="btn-'+id+'">'+esc(btn)+'</button>':'')}
async function jget(u,noAbort){
  if(noAbort){const r=await fetch(u);return r.json()}
  const c=new AbortController(); _abortCtl.add(c);
  try{const r=await fetch(u,{signal:c.signal});return r.json()}
  finally{_abortCtl.delete(c)}
}
async function jpost(u,b){
  const c=new AbortController(); _abortCtl.add(c);
  try{
    const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify(b),signal:c.signal});
    return r.json();
  } finally{_abortCtl.delete(c)}
}

const CLASSES={1:'Warrior',2:'Paladin',3:'Hunter',4:'Rogue',5:'Priest',6:'Death Knight',7:'Shaman',8:'Mage',9:'Warlock',10:'Monk',11:'Druid'};

let overview=null, selToon=null, selDest=null;
let overviewSeq=0;   // loadOverview runs on timers AND on every button
                     // click - without a sequence guard an OLDER response
                     // can land after a newer one and stomp `overview`,
                     // rendering stale truth (live 2026-12-02: bringing one
                     // toon online made another show offline until the next
                     // poll) - only the newest response may be applied
const MVERBS={farm:'farming in',travel:'travelling to',vendor:'selling in'};
function xphr(name){const p=((overview.progress||{}).rows)||[];
  for(const r of p){if(r[0]===name)return r[7]}return null}
function gold(name){const w=((overview.wallets||{}).rows)||[];
  for(const r of w){if(r[0]===name)return parseInt(r[3])||0}return 0}
// THE SORT (operator 2026-12-01): click a header to sort, click
// again to reverse. The column list mirrors the census row order.
// The sort state and the header bindings live at TOP LEVEL: binding them
// inside loadOverview re-ran the 'let sortBy=null' on every refresh, so
// a click set the arrow but the re-render reset the key and nothing
// sorted (live 2026-12-02: 'the arrow changes position, nothing else').
const SORT_COLS=['toon','account','lvl','class','map','zone','online','guild','group'];
let sortBy=null, sortDir=1;
// the bag scan store (fed by loadWarnings every 1s) - TOP LEVEL like the
// sort key: declaring it inside loadOverview re-ran 'let bagsData={}' on
// every refresh, so the table always rendered '?' (live 2026-12-02)
let bagsData={};
function sortRows(rows){
  if(!sortBy) return rows;
  const idx=SORT_COLS.indexOf(sortBy);
  if(idx<0) return rows;
  return rows.slice().sort((a,b)=>{
    let x=a[idx], y=b[idx];
    if(sortBy==='lvl'||sortBy==='map'||sortBy==='online'||sortBy==='group'){
      x=parseInt(x)||0; y=parseInt(y)||0;
      return (x-y)*sortDir;
    }
    // the class column DISPLAYS the class name (CLASSES[id]) - sort by the
    // displayed name, not the raw id as a string (live 2026-12-02: sorting
    // by class put warrior/warlock on top by stringified id, not name)
    if(sortBy==='class'){
      x=String(CLASSES[x]||x||'').toLowerCase();
      y=String(CLASSES[y]||y||'').toLowerCase();
    }else{
      x=String(x||'').toLowerCase(); y=String(y||'').toLowerCase();
    }
    return (x<y?-1:x>y?1:0)*sortDir;
  });
}
SORT_COLS.forEach((c)=>{
  const h=$('h-'+c);
  if(!h) return;
  h.style.cursor='pointer'; h.title='click to sort by '+c;
  h.onclick=()=>{
    if(sortBy===c){ sortDir=-sortDir; } else { sortBy=c; sortDir=1; }
    document.querySelectorAll('th').forEach(t=>t.textContent=t.textContent.replace(/ [\u25b4\u25be]/g,''));
    h.textContent=h.textContent.replace(/ [\u25b4\u25be]/g,'')+(sortDir>0?' \u25be':' \u25b4');
    loadOverview();
  };
});

async function loadOverview(){
  const my=++overviewSeq;
  let o; try{ o=await jget('/api/overview') }catch(e){ return }
  if(my!==overviewSeq) return;   // a newer overview already landed
  overview=o;
  const t=o.tunnel||{}, d=o.census||{};
  chip('tunnel', t.ok===true, 'chat-tunnel '+(t.ok?'up':'down'));
  chip('db', d.ok===true, 'db-search '+(d.ok?'up':'down'));
  chip('leo', o.leo_active===true, 'Leo session '+(o.leo_active?'up':'down'),
       o.leo_active?'stop':'start');
  chip('refresh', true, 'updated '+o.queried_at);
  const tot=((o.wallets||{}).rows||[]).reduce((a,r)=>a+(parseInt(r[3])||0),0);
  const w=o.world||{};
  const wch=$('chip-world');
  if(w.state==='up'){
    wch.className='chip up';
    const upm=Math.floor((w.uptime_s||0)/60);
    wch.textContent='world up '+(upm>=60?Math.floor(upm/60)+'h'+(upm%60)+'m':upm+'m');
  }else if(w.state==='silent'){
    wch.className='chip down';
    const agm=Math.floor((w.age_s||0)/60);
    wch.textContent='world SILENT '+agm+'m';
    wch.title='the worldserver last wrote its heartbeat '+agm+' minutes ago - it is down or frozen';
  }else{
    wch.className='chip down';
    wch.textContent='world ?';
    wch.title=(w.reason||'uptime unavailable');
  }
  $('chip-gold').className='chip up';
  $('chip-gold').textContent='gold '+(tot/10000).toFixed(1)+'g';
  const bl=$('btn-leo'); if(bl) bl.onclick=async()=>{
    bl.disabled=true;
    await jpost('/api/leo',{action: overview.leo_active?'stop':'start'});
    setTimeout(loadOverview, 1500);
  };

  // Leo's group -> badge map (member name -> raid/party + leader)
  const g=o.leo_group||{}; const gmap={};
  if(g.ok){
    for(const r of (g.rows||[])){
      const type=parseInt(r[0])||0;
      gmap[r[4]]={kind:(type&2)?'raid':'party', leader:r[3], subgroup:r[8]};
    }
  }
  const badge=(name)=>{
    const m=gmap[name];
    return m?'<span class="badge '+m.kind+'" title="leader '+esc(m.leader)+', subgroup '+esc(m.subgroup)+'">'+m.kind+'</span>':'';
  };

  const tb=$('bots').querySelector('tbody'); tb.innerHTML='';
  const mbadge=(name)=>{
  const m=((overview.missions||{}).missions||{})[name];
  if(m) return '<span class="badge '+(m.kind==='farm'?'raid':'party')+'" title="pid '+esc(m.pid)+'">'+esc(MVERBS[m.kind]||m.kind)+' '+esc(m.name)+'</span>';
  const st=((overview.states||{})[name.toLowerCase()]||{});
  if(st.state) return '<span class="badge sys" title="state set via the GUI">'+esc(st.state)+'</span>';
  return '<span class="off">&mdash;</span>';
};
function lvlPctCell(name){
  // the level tracker (operator 2026-11-30): progress toward the next
  // level, from the once-a-minute DB poll
  const l=(((overview||{}).levels)||{})[name];
  if(!l) return '<td class="off" title="no level data yet (the tracker polls the DB once a minute)">?</td>';
  const pct=parseFloat(l.pct)||0;
  const cls=(pct>=90)?'on':(pct>=50)?'pending':'off';
  return '<td class="'+cls+'" title="'+esc(String(l.xp))+' of '+esc(String(l.next))
    +' xp toward level '+esc(String(l.level+1))+' - the DB is the last save">'
    +esc(l.pct)+'%</td>';
}
function goldCell(name){
  // per-toon money from overview.wallets (get_wallets), formatted g/s/c
  const rows=((overview||{}).wallets||{}).rows||[];
  const row=rows.find(x=>x[0]===name);
  if(!row) return '<td class="off">?</td>';
  const c=parseInt(row[3])||0;
  const g=Math.floor(c/10000), si=Math.floor((c%10000)/100), cu=c%100;
  return '<td title="'+c+' copper">'+(g?g+'g ':'')+(si?si+'s ':'')+cu+'c</td>';
}
function groupCell(name){
  // leader name; blue = 5-man party, red = raid (groupType 2)
  const gr=((overview||{}).groups||{});
  const rows=gr.rows||[];
  const row=rows.find(x=>x[0]===name);
  if(!row) return '<span class="off">&mdash;</span>';
  const raid=String(row[2])==='2';
  return '<span class="badge" style="color:'+(raid?'#ff6b6b':'#6bb8ff')+'" title="'+(raid?'raid':'party')+' led by '+esc(row[1])+'">'+esc(row[1])+'</span>';
}

function bagsCell(name){
  const b=bagsData[name];
  if(!b) return '<td class="off" title="no bag data yet - the bag scan feeds this every 1s; a persistent ? means the scan is failing (see the warning line above the table)">?</td>';
  // color by FULLNESS (operator 2026-12-02): red >= 80% full, orange
  // >= 60%, green below - not by absolute free slots
  const full=(b.cap>0)?(b.used/b.cap):0;
  const cls=(full>=0.8)?'timeout':(full>=0.6)?'pending':'on';
  return '<td class="'+cls+'" title="capacity '+b.cap+' - used '+b.used+' ('+Math.round(full*100)+'% full)">'+b.free+'/'+b.cap+'</td>';
}
function onlineCell(name, dbOnline){
  const t=(((overview.truth|| {}))&&overview.truth[name])||{};
  if(t.state==='live')
    return '<td class="on" title="answered a live position probe - proof of life, whatever the DB flag says">live</td>';
  if(t.state==='db_online')
    return '<td class="pending" title="'+esc(t.why||'')+' - the reconciler is verifying">online (DB)</td>';
  return '<td class="off" title="'+esc(t.why||'offline')+'">offline</td>';
}
function zoneCell(name, zoneId){
  const p=(((overview.positions||{}).positions)||{})[name];
  if(p && p.zone && (Date.now()/1000 - p.ts) < 1800){
    return '<td class="on" title="live position: '+esc(p.x.toFixed(1)+', '+p.y.toFixed(1))+' (map '+esc(p.map)+')">'+esc(p.zone)+'</td>';
  }
  return '<td>'+esc(zoneId)+'</td>';
}
const row=(r)=>'<tr><td><input type="checkbox" class="selbox" data-name="'+esc(r[0])+'"></td><td><a href="#" class="toonlink" data-name="'+esc(r[0])+'">'+esc(r[0])+'</a></td><td>'+esc(r[1])+'</td><td>'+esc(r[2])+'</td><td>'+esc(CLASSES[r[3]]||r[3])+'</td>'+zoneCell(r[0], r[5])+'</td>'
    +onlineCell(r[0], String(r[6]))+'<td>'+esc(r[7]||'')+'</td>'
    +'<td>'+groupCell(r[0])+'</td><td>'+mbadge(r[0])+'</td>'
    +'<td>'+esc(xphr(r[0])!==null?Math.round(xphr(r[0])):'')+'</td>'
    +lvlPctCell(r[0])
    +goldCell(r[0])
    +bagsCell(r[0])
    +'<td><button data-name="'+esc(r[0])+'" class="livebtn">live</button> <button data-name="'+esc(r[0])+'" class="grpbtn">group</button></td></tr>';
  if((o.leo_char||{}).ok && (o.leo_char.rows||[]).length){
    const c=o.leo_char.rows[0];   // get_character: name,account,level,race,class,map,zone,money,totaltime,online
    tb.innerHTML=row([c[0],c[1],c[2],c[4],c[5],c[6],c[9],'']);
  }
  if(d.ok){
    for(const r of sortRows((d.rows||[]).filter(r=>r[0]!==(o.leo_name||'Leo')))) tb.innerHTML+=row(r);
    document.querySelectorAll('.selbox').forEach(b=>{b.checked=selBots.has(b.dataset.name)});
    $('batch-count').textContent=selBots.size;
    $('bots-note').textContent=(d.row_count||0)+' bot rows - '+d.caveat;
  if(o.live_silent){
    const ws=(o.world||{}).state==='silent'
      ? ' THE WORLDSERVER ITSELF has stopped writing its heartbeat (last '+Math.floor((o.world.age_s||0)/60)+'m ago) - the server is down or frozen, not just the fleet.'
      : ' The Leo session or the fleet is not answering; the worldserver heartbeat is fresh.';
    $('warnings').innerHTML='<p class="err" style="margin:2px 0">&#9888; LIVE PROBES ARE SILENT.'+ws+' Nothing is verified right now.</p>'+$('warnings').innerHTML;
  }
  const pnote=[];
  if(!((o.progress||{}).ok)) pnote.push('leveling progress unavailable: '+esc(((o.progress||{}).error||{}).message||'db-search'));
  if(!((o.missions||{}).ok)) pnote.push('mission registry unavailable: '+esc(((o.missions||{}).error||{}).message||'engine'));
  if(pnote.length) $('bots-note').innerHTML+='<br><span class="err">'+pnote.join(' | ')+'</span>';
  } else if(!(o.leo_char||{}).ok) {
    $('bots-note').innerHTML='<span class="err">'+esc((d.error||{}).message||'db-search unreachable')+'</span>';
  }
  tb.querySelectorAll('button.livebtn').forEach(b=>b.onclick=()=>livePos(b));
  tb.querySelectorAll('button.grpbtn').forEach(b=>b.onclick=()=>grpCheck(b));
  tb.querySelectorAll('a.toonlink').forEach(a=>a.onclick=(e)=>{e.preventDefault();openModal(a.dataset.name)});
}

// ---- toon modal: identity + grouped actions (director's rails) --------
function modalFeedRender(){
  // THE MIRROR (operator 2026-11-30): the main chat window with a name
  // filter - renders the SHARED stream (feedBuf), never its own fetch.
  // An empty stream says so honestly; nothing fails silently.
  const name=selToon;
  const el=$('modal-feed'); if(!el||!name) return;
  try{
    modalFeedRenderInner(el, name);
  }catch(err){
    el.innerHTML='<p class="err">MIRROR RENDER FAILED: '+esc(String(err&&err.message||err))
      +' - this is the error, not a mystery. The main feed keeps running.</p>';
  }
}
function modalFeedRenderInner(el, name){
  const rows=feedBuf.filter(x=>{
    if(isProbeNoise(x))return false;             // probe machinery
    const t=x.target||'', snd=x.sender||'';
    return t===name||snd===name;
  }).slice(-60);
  el.innerHTML=rows.length?rows.map(x=>{
    const dir=x.direction==='sent'?'&gt;':'&lt;';
    const who=esc(x.direction==='sent'?(x.target||''):(x.sender||''));
    const tsx=evTs(x);
    return '<div>'+esc(tsx)+' '+dir+' '+who+': '
      +esc(x.command||'')+'</div>';
  }).join(''):(feedBuf.length
    ? '<div class="note">no traffic with this toon in the recent stream</div>'
    : '<div class="note">the chat stream has not loaded yet</div>');
  el.scrollTop=el.scrollHeight;
}
async function openModal(name){
  selToon=name; selDest=null;
  const o=overview||{};
  const m=((o.missions||{}).missions||{})[name];
  const w=((o.wallets||{}).rows||[]).find(r=>r[0]===name);
  const x=xphr(name);
  const box=$('toon-modal-box');
  box.innerHTML='<h3>'+esc(name)+'</h3>'
    +'<div class="meta">account '+esc((w&&w[1])||'?')+' &middot; lvl '+esc((w&&w[2])||'?')
    +' &middot; '+(gold(name)/10000).toFixed(1)+'g'
    +(x!==null?' &middot; '+Math.round(x)+' xp/hr':'')
    +(((overview||{}).levels||{})[name]?' &middot; '
      +esc((((overview||{}).levels||{})[name]).pct)+'% to lvl '
      +esc(String((((overview||{}).levels||{})[name]).level+1)):'')
    +(m?' &middot; <b>'+esc(MVERBS[m.kind]||m.kind)+' '+esc(m.name)+'</b>':'')
    +'</div>'
    +'<div id="handplay-row" style="margin:6px 0"></div>'
    +(name===((overview||{}).leo_name)
       ? '<div class="sect"><b>existence</b>the master session - his '
         +'on/off is the SESSION, not a bot command: '
         +'<button id="op-leo-session">toggle Leo session</button></div>'
       : '<div class="sect"><b>existence</b>'
         +'<button id="op-online">bring online</button> '
         +'<button id="op-offline">take offline</button> '
         +'<button id="op-leave">leave party</button></div>')
    +(name===((overview||{}).leo_name)
       ? '<div class="sect"><b>LEO CHANNELS</b> (raw, from his session - Enter sends)'
         +'<div>guild <input id="chan-guild" style="width:60%"></div>'
         +'<div>raid &nbsp;<input id="chan-raid" style="width:60%"></div>'
         +'<div>party <input id="chan-party" style="width:60%"></div>'
         +'<div>say &nbsp;&nbsp;<input id="chan-say" style="width:60%"></div>'
         +'</div>'
       : '<div class="sect"><b>raw to '+esc(name)+'</b> (Enter sends; a leading . is a GM line)'
         +'<input id="modal-raw" placeholder="whisper text or .playerbots ..." style="width:70%">'
         +'<button id="modal-raw-send" class="warn">send</button>'
         +'<span id="modal-raw-out" class="note"></span>'
         +'<div style="margin-top:6px"><button id="op-maintenance">'
         +'maintenance (repair / junk / reagents)</button> '
         +'<button id="op-position">live position</button> '
         +'<span id="op-position-out" class="note"></span></div></div>')
    +'<div class="sect"><b>chat with '+esc(name)+'</b>'
    +'<div id="modal-feed" style="max-height:220px;overflow-y:auto;'
    +'background:#10141a;border:1px solid var(--line);padding:4px;'
    +'font:12px monospace;white-space:pre-wrap"></div></div>'
    +'<div class="sect"><b>missions (destination required)</b>'
    +'<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:6px">'
    +'<input id="dest-in" placeholder="destination (game_tele), e.g. BootyBay" style="width:240px">'
    +'<button id="dest-search">find</button>'
    +'<input id="mat-in" placeholder="or farm what? (mat, e.g. Peacebloom)" style="width:240px">'
    +'<button id="mat-search">mats</button></div>'
    +'<div id="dest-list"></div><div id="dest-picked"></div>'
    +'<div style="display:flex;gap:6px;flex-wrap:wrap">'
    +'<button id="op-travel" class="warn" disabled>travel there</button>'
    +'<button id="op-farm" class="warn" disabled>farm there</button>'
    +'<button id="op-vendor" class="warn" title="no destination needed - the bot sells to the NEAREST vendor wherever it stands; pick a town only for the old teleport run">vendor (sell here)</button></div>'
    +'<div class="sect"><b>rpg (grind pool)</b>'
    +'<div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">'
    +'<select id="lvl-track">'
    +'<option value="wotlk">wotlk track (to 80)</option>'
    +'<option value="tbc">tbc track (to 70)</option>'
    +'<option value="vanilla">vanilla track (to 60)</option></select>'
    +'<button id="op-level" class="warn">start rpg (auto zone from level)</button>'
    +'<span id="lvl-out" class="note"></span></div></div>'
    +'<div class="sect"><b>states (nc-only presets)</b>'
    +'<div style="display:flex;gap:6px;flex-wrap:wrap">'
    +'<button id="op-gather">gather</button>'
    +'<button id="op-leveling">leveling</button>'
    +'<button id="op-follow">follow</button>'
    +'<button id="op-idle">idle</button>'
    +'<button id="op-farmzone">farm zone (summon)</button> '
    +'<select id="farm-prof"><option value="mining">mining</option>'
    +'<option value="herb">herb</option>'
    +'<option value="skinning">skinning</option></select> '
    +'<button id="op-standdown" style="background:var(--err)">stand down</button> '
    +'<button id="op-status">what are you doing?</button></div></div>'
    +'<p class="note" id="mission-result"></p>'
    +'<div style="margin-top:10px"><button id="op-close">close</button></div>';
  const hp=(((o.handplay||{}).handplay)||[]);
  $('handplay-row').innerHTML = hp.includes(name.toLowerCase())
    ? '<span class="badge timeout">hand-play - commands refused</span> '
      +'<button id="op-hpunlock">allow commands (remove lock)</button>'
    : '<button id="op-hplock">mark hand-play (refuse commands)</button>';
  const hpbtn=$('op-hpunlock')||$('op-hplock');
  hpbtn.dataset.label=hpbtn.textContent;
  hpbtn.onclick=()=>{
    if(hpbtn.dataset.armed!=='1'){hpbtn.dataset.armed='1';hpbtn.textContent='CONFIRM?';setTimeout(()=>{hpbtn.dataset.armed='0';hpbtn.textContent=hpbtn.dataset.label},2500);return}
    hpbtn.dataset.armed='0';hpbtn.textContent=hpbtn.dataset.label;hpbtn.disabled=true;
    jpost('/api/handplay',{toon:name,on:hpbtn.id==='op-hplock'}).then(async()=>{
      await loadOverview(); openModal(name);});
  };
  $('toon-modal').style.display='flex';
  $('toon-modal').onclick=(e)=>{if(e.target.id==='toon-modal')closeModal()};
  $('op-close').onclick=closeModal;
  function pickDest(n){selDest=n;$('dest-picked').innerHTML='destination: <b style="color:var(--warn)">'+esc(n)+'</b>';
    ['op-travel','op-farm'].forEach(id=>$(id).disabled=false);}
  $('dest-search').onclick=async()=>{
    const q=await jpost('/api/query',{tool:'get_game_tele',params:{name:$('dest-in').value}});
    $('dest-list').innerHTML=(q.ok&&q.rows.length)?q.rows.map(r=>'<button class="destbtn" data-n="'+esc(r[0])+'">'+esc(r[0])+' (map '+esc(r[1])+')</button>').join(' '):'<span class="err">'+esc((q.error||{}).message||'no match')+'</span>';
    $('dest-list').querySelectorAll('.destbtn').forEach(b=>b.onclick=()=>pickDest(b.dataset.n));
  };
  $('mat-search').onclick=async()=>{
    const q=await jpost('/api/query',{tool:'get_mat_spawns',params:{mat:$('mat-in').value}});
    $('dest-list').innerHTML=(q.ok&&q.rows.length)?q.rows.map(r=>'<button class="destbtn" data-n="'+esc(r[0])+'">'+esc(r[0])+' ('+esc(r[2])+' spawns)</button>').join(' '):'<span class="err">'+esc((q.error||{}).message||'no match')+'</span>';
    $('dest-list').querySelectorAll('.destbtn').forEach(b=>b.onclick=()=>pickDest(b.dataset.n));
  };
  const confirmable=(btn,op,preset)=>{
    btn.onclick=()=>{
      if(btn.dataset.armed!=='1'){btn.dataset.armed='1';btn.textContent='CONFIRM?';setTimeout(()=>{btn.dataset.armed='0';btn.textContent=btn.dataset.label},2500);return}
      btn.dataset.armed='0';btn.textContent=btn.dataset.label;
      btn.disabled=true; const lbl=btn.dataset.label; btn.textContent='sending...';
      runMission(op,preset).finally(()=>{btn.disabled=false;btn.textContent=lbl;});
    };
  };
  // the live position read, in the modal (was row-only): submit, then
  // POLL the reply by correlation (live 2026-12-01: it printed the
  // submission receipt - the correlation was right, the answer never
  // followed). Same flow as the row's live button.
  const pb=$('op-position');
  if(pb){pb.onclick=async()=>{
    pb.disabled=true; const out=$('op-position-out');
    out.textContent='probing...';
    try{
      const r=await jpost('/api/live',{bot:selToon,query:'position'});
      if(!r.ok){ out.textContent='FAILED: '+((r.error||{}).message||'?'); pb.disabled=false; return }
      const cid=(r.result||{}).correlation_id;
      for(let i=0;i<12;i++){
        await new Promise(res=>setTimeout(res,1000));
        const rr=await jget('/api/reply?cid='+encodeURIComponent(cid));
        if(rr.ok){
          const rep=(rr.result||{}).reply;
          if(rep){
            out.textContent='live';
            // the answer lands IN THE CHAT WINDOW (live 2026-12-01:
            // 'it does do the inline text correctly, it just prints
            // this above the text window') - the position answer
            // reads in context with the conversation
            const el=$('modal-feed');
            if(el){ el.insertAdjacentHTML('beforeend',
              '<div style="color:var(--acc)">[live position] '
              +esc(rep.command)+'</div>');
              el.scrollTop=el.scrollHeight; }
            pb.disabled=false; return
          }
          if((rr.result||{}).sent && rr.result.sent.status!=='pending'){
            out.textContent='no answer (sent, not replied - probe window closed)';
            pb.disabled=false; return;
          }
        }
        out.textContent='asking... ('+(i+1)+'s)';
      }
      out.textContent='no answer within 12s - the bot is not answering position probes';
    }catch(e){ out.textContent='FAILED: '+e; }
    pb.disabled=false;
  };}
  const mtb=$('op-maintenance');
  if(mtb){mtb.dataset.label=mtb.textContent;confirmable(mtb,'maintenance');
    mtb.addEventListener('click',()=>{ if(mtb.disabled)return;
      mtb.disabled=true; const lb=mtb.textContent; mtb.textContent='sending...';
      jpost('/api/mission',{bot:selToon,op:'maintenance'}).then(r=>{
        mtb.textContent=(r.ok?'maintenance whispered':'FAILED');
        setTimeout(()=>{mtb.textContent=lb;},3000);
      }).catch(()=>{mtb.textContent=lb;}).finally(()=>{mtb.disabled=false;});
    });}
  ['op-travel','op-farm','op-vendor','op-standdown','op-online','op-offline','op-leave']
    .forEach(id=>{const b=$(id);if(!b)return;
      b.dataset.label=b.textContent;confirmable(b,id.slice(3));});
  // the cockpit console: whisper default = the opened toon; '.' = GM
  const mrb=$('modal-raw-send');
  if(mrb){mrb.onclick=async()=>{
    const r=await jpost('/api/mission',{op:'raw',raw:$('modal-raw').value,bot:selToon});
    $('modal-raw-out').textContent=r.ok?('sent: '+(r.line||'')):('REFUSED: '+((r.error||{}).message||'?'));
    $('modal-raw').value='';
  };
  $('modal-raw').addEventListener('keydown',e=>{if(e.key==='Enter')mrb.click();});}
  // LEO's channel rows
  [['guild','chan-guild'],['raid','chan-raid'],['party','chan-party'],['say','chan-say']]
  .forEach(([chan,id])=>{const inp=$(id);if(!inp)return;
    inp.addEventListener('keydown',async e=>{
      if(e.key!=='Enter'||!inp.value.trim())return;
      const r=await jpost('/api/mission',{op:'raw',raw:inp.value,channel:chan});
      inp.value=r.ok?'':('FAILED: '+((r.error||{}).message||'?'));
    });});
  // the modal chat: that toon's recent traffic, live (2.5s refresh)
  if(window._modalFeedTimer){clearInterval(window._modalFeedTimer);}
  modalFeedRender();
  window._modalFeedTimer=setInterval(()=>{ if(selToon===name) modalFeedRender(); },2500);
  const lbs=$('op-leo-session');
  if(lbs){lbs.onclick=async()=>{
    const r=await jpost('/api/leo',{action:((overview||{}).leo_active?'stop':'start')});
    lbs.textContent=r.ok?('Leo session '+(r.active?'up':'down')+' (give it a minute)'):(('FAILED: '+(r.error||{}).message)||'?');
    setTimeout(loadOverview,2500);
  };}
  $('op-farmzone').onclick=async()=>{
    const out=$('mission-result'); out.textContent='gating...';
    const r=await jpost('/api/mission',{bot:selToon,op:'farmzone',
      dest:(selDest||'')+'|'+($('farm-prof').value||'mining')});
    const det=r.ok?((r.result&&r.result.detail)||'started')
      :((r.error&&r.error.message)||'refused');
    out.innerHTML=r.ok?'<span class="on">'+esc(det)+'</span>':'<span class="err">'+esc(det)+'</span>';
  };
  const lvlb=$('op-level');
  if(lvlb){lvlb.addEventListener('click',async()=>{ if(lvlb.disabled)return;
    lvlb.disabled=true;
    const r=await jpost('/api/mission',{bot:selToon,op:'rpg',
      dest:($('lvl-track')||{}).value||'wotlk'});
    const out=$('lvl-out');
    out.textContent=r.ok
      ?('band '+r.plan.band+' -> '+r.plan.zone+' (lvl '+r.plan.level+', '+r.plan.track+')')
      :('REFUSED: '+(((r.error||{}).message)||'?'));
    setTimeout(loadOverview,1500);
    setTimeout(()=>{lvlb.disabled=false;},2000);
  });}
  ['op-gather','op-leveling','op-follow','op-idle']
    .forEach(id=>{const b=$(id);b.dataset.label=b.textContent;confirmable(b,'state',id.slice(3));});
  $('op-status').onclick=async()=>{
    const out=$('mission-result'); out.textContent='asking...';
    const r=await jpost('/api/mission',{bot:selToon,op:'status'});
    const det=r.ok?((r.result&&r.result.detail)||''):(r.error&&r.error.message)||'no answer';
    out.innerHTML=r.ok?'<span class="on">'+esc(det)+'</span>':'<span class="err">'+esc(det)+'</span>';
  };
  async function runMission(op,preset){
    const out=$('mission-result'); out.textContent='submitting...';
    const r=await jpost('/api/mission',{bot:selToon,op:op,dest:preset||((op==='standdown'||op==='online'||op==='offline'||op==='leave'||op==='status')?undefined:selDest)});
    const det=r.ok?((r.results||[]).map(x=>x.status+': '+x.detail).join(' | ')):((r.error||{}).message||(r.result||{}).detail);
    out.innerHTML=r.ok?'<span class="on">'+esc((r.results||[]).length+' order(s): '+det)+'</span>':'<span class="err">'+esc(det)+'</span>';
    setTimeout(loadOverview,1500);
  }
}
function closeModal(){$('toon-modal').style.display='none';selToon=null}

// ---- fleet-wide actions (ALL broadcast through the same rails) ----------
async function fleetAction(op,label){
  const b=$('panic');
  if(b.dataset.armed!=='1'){b.dataset.armed='1';b.textContent='CONFIRM '+label+'?';
    setTimeout(()=>{b.dataset.armed='0';b.textContent=b.dataset.label},3000);return}
  b.dataset.armed='0';b.textContent=b.dataset.label;
  b.disabled=true;
  const r=await jpost('/api/mission',{bot:'ALL',op:op});
  b.disabled=false;
  if(r.ok){setTimeout(loadOverview,1500)}
}
$('panic').dataset.label='STAND DOWN ALL';
$('panic').onclick=()=>fleetAction('standdown','stand-down-all');
$('fleet-online').onclick=async()=>{
  const b=$('fleet-online');
  if(b.dataset.armed!=='1'){b.dataset.armed='1';b.textContent='CONFIRM all online?';setTimeout(()=>{b.dataset.armed='0';b.textContent='all online'},3000);return}
  b.dataset.armed='0';b.textContent='all online';b.disabled=true;
  await jpost('/api/mission',{bot:'ALL',op:'online'});b.disabled=false;setTimeout(loadOverview,1500);
};
$('db-sweep').onclick=async()=>{
  const b=$('db-sweep'); b.disabled=true; b.textContent='sweeping...';
  await jget('/api/sweep');
  b.textContent='db sweep'; b.disabled=false;
  setTimeout(loadOverview,2500);
};
$('status-sweep').onclick=async()=>{
  const b=$('status-sweep');
  if(b.dataset.armed!=='1'){b.dataset.armed='1';b.textContent='CONFIRM sweep?';setTimeout(()=>{b.dataset.armed='0';b.textContent='status sweep'},3000);return}
  b.dataset.armed='0';b.textContent='status sweep';b.disabled=true;
  const r=await jpost('/api/mission',{bot:'ALL',op:'status'});
  b.disabled=false;
  if(r.ok){setTimeout(loadOverview,1500)}
};
$('disband').onclick=async()=>{
  const b=$('disband');
  if(b.dataset.armed!=='1'){b.dataset.armed='1';b.textContent='CONFIRM disband?';setTimeout(()=>{b.dataset.armed='0';b.textContent='disband party'},3000);return}
  b.dataset.armed='0';b.textContent='disband party';b.disabled=true;
  await jpost('/api/mission',{bot:'Leo',op:'disband'});b.disabled=false;setTimeout(loadOverview,1500);
};
$('fleet-offline').onclick=async()=>{
  const b=$('fleet-offline');
  if(b.dataset.armed!=='1'){b.dataset.armed='1';b.textContent='CONFIRM all offline?';setTimeout(()=>{b.dataset.armed='0';b.textContent='all offline'},3000);return}
  b.dataset.armed='0';b.textContent='all offline';b.disabled=true;
  await jpost('/api/mission',{bot:'ALL',op:'offline'});b.disabled=false;setTimeout(loadOverview,1500);
};


async function livePos(btn){
  const name=btn.dataset.name, cell=btn.parentElement;
  btn.disabled=true; cell.querySelector('.live')?.remove();
  const r=await jpost('/api/live',{bot:name,query:'position'});
  const s=document.createElement('span'); s.className='live';
  if(!r.ok){ s.className='err'; s.textContent=' '+((r.error||{}).message||'tunnel unreachable'); cell.appendChild(s); btn.disabled=false; return }
  const cid=(r.result||{}).correlation_id;
  s.textContent=' asking...'; cell.appendChild(s);
  for(let i=0;i<12;i++){
    await new Promise(res=>setTimeout(res,1000));
    const rr=await jget('/api/reply?cid='+encodeURIComponent(cid));
    if(rr.ok){
      const rep=(rr.result||{}).reply;
      if(rep){ s.textContent=' '+rep.command; btn.disabled=false; return }
      if((rr.result||{}).sent && rr.result.sent.status!=='pending'){
        s.textContent=' offline - truth is db-search'; btn.disabled=false; return }
    }
  }
  s.textContent=' no reply in window'; btn.disabled=false;
}

async function grpCheck(btn){
  const name=btn.dataset.name, cell=btn.parentElement;
  btn.disabled=true; cell.querySelector('.grp')?.remove();
  const r=await jpost('/api/query',{tool:'get_group_membership',params:{toon:name}});
  const s=document.createElement('span'); s.className='live grp';
  if(r.ok && r.row_count>0){
    const type=parseInt(r.rows[0][0])||0, kind=(type&2)?'raid':'party';
    s.innerHTML='<span class="badge '+kind+'">'+kind+'('+r.row_count+')</span> leader '+esc(r.rows[0][3]);
  } else if(r.ok){ s.textContent=' ungrouped'; }
  else { s.className='err'; s.textContent=' '+((r.error||{}).message||'db-search unreachable'); }
  cell.appendChild(s); btn.disabled=false;
}

// ---- live feed: chat-tunnel cursor seam (get_events_since + wait_for_events)
let cursor=0, feedOn=true;
let feedShowProbes=false;   // probe noise hidden by default (operator 2026-11-29)
function isProbeNoise(ev){
  return (ev.raw_line||'').startsWith('.playerbots inspect');
}
function evTs(x){
  // ts comes in two shapes: an ISO string (the tunnel's DB) or a
  // number (unix seconds, live) - format BOTH honestly
  const t=x.ts;
  if(t==null) return '';
  if(typeof t==='number'){
    const d=new Date(t*1000);
    return ('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2)+':'+('0'+d.getSeconds()).slice(-2);
  }
  return String(t).slice(11,19);
}
// THE ABORT REGISTRY (operator 2026-12-01): every fetch registers its
// controller; abortAll cancels the stuck ones + sweeps the queue slots
const _abortCtl=new Set();
function abortAll(){
  let n=0;
  for(const c of _abortCtl){ try{c.abort();n++;}catch(e){} }
  _abortCtl.clear();
  fetch('/api/abort',{method:'POST'}).then(()=>{},()=>{});
  $('abort-out').textContent='aborted '+n+' stuck request(s); queue slots released';
  setTimeout(()=>{$('abort-out').textContent='';},4000);
  setTimeout(loadOverview,600);
}
const feedBuf=[];   // the shared stream: the main feed AND the modal
                   // mirror render from the SAME buffer (operator
                   // 2026-11-30: 'basically just the main chat window
                   // with a filter on it' - one stream, two views)
function addEvent(ev){
  feedBuf.push(ev); while(feedBuf.length>400) feedBuf.shift();
  if(typeof selToon==='string'&&selToon) modalFeedRender();
  if(isProbeNoise(ev)&&!feedShowProbes) return;
  const f=$('feed');
  const div=document.createElement('div'); div.className='ev';
  const ch=ev.channel?' <span class="badge sys">'+esc(ev.channel)+'</span>':'';
  const stat=ev.direction==='sent'?' <span class="badge '+esc(ev.status)+'">'+esc(ev.status)+'</span>'
    :(ev.matched_correlation_id?' <span class="badge replied">matched</span>':' <span class="badge timeout">unmatched</span>');
  div.innerHTML='<span class="dir-'+esc(ev.direction)+'">'+esc(ev.direction)+'</span> '+esc(ev.ts)
    +' '+esc(ev.sender)+' &rarr; '+esc(ev.target)+stat+ch+' '+esc(ev.command)
    +(ev.correlation_id?' <span title="correlation_id">['+esc(ev.correlation_id)+']</span>':'')
    +'<div class="raw">'+esc(ev.raw_line)+'</div>';
  f.appendChild(div);
  while(f.children.length>200) f.removeChild(f.firstChild);
  f.scrollTop=f.scrollHeight;
}
async function feedLoop(){
  let first; try{ first=await jget('/api/events?after_id=0&limit=200',true) }catch(e){ setTimeout(feedLoop,3000); return }
  if(first.ok){ for(const ev of (first.result.events||[])) addEvent(ev); cursor=first.result.last_id }
  else $('feed').innerHTML='<p class="err">'+esc((first.error||{}).message||'chat-tunnel unreachable')+'</p>';
  while(feedOn){
    let w; try{ w=await jget('/api/events/wait?after_id='+cursor+'&timeout=20',true) }catch(e){ await new Promise(r=>setTimeout(r,3000)); continue }
    if(w.ok){ for(const ev of (w.result.events||[])) addEvent(ev); cursor=w.result.last_id }
    else if((w.error||{}).code==='unreachable'){ $('feed').innerHTML='<p class="err">'+esc((w.error||{}).message)+'</p>'; await new Promise(r=>setTimeout(r,3000)) }
  }
}
$('abort-btn').onclick=abortAll;
$('feed-probes').onchange=(e)=>{ feedShowProbes=e.target.checked; };
feedLoop();

// ---- catalog browser
let catalogs=null;
async function loadCatalogs(){
  try{ catalogs=await jget('/api/catalogs') }catch(e){ return }
  renderTools();
}
function renderTools(){
  const list=$('tools'); list.innerHTML='';
  const cat=(catalogs.db_search||{});
  if(!cat.ok){ list.innerHTML='<p class="err">'+esc((cat.error||{}).message||'unreachable')+'</p>'; return }
  for(const it of (cat.rows||[])){
    const b=document.createElement('button'); b.textContent=it.name;
    if(curTool===it.name) b.className='sel';
    b.onclick=()=>{curTool=it.name; renderTools(); renderDetail(it)};
    list.appendChild(b);
  }
}
let curTool=null;
function renderDetail(it){
  const d=$('tool-detail');
  let form='';
  for(const k of Object.keys(it.params||{})){
    form+='<label style="display:block;margin:6px 0">'+esc(k)+': <input id="p_'+esc(k)+'" style="width:60%"></label>';
  }
  d.innerHTML='<b style="color:var(--acc)">'+esc(it.name)+'</b>'
    +'<p class="note">'+esc(it.can||'')+'</p>'
    +(it.cannot?'<p class="note">does NOT answer: '+esc(it.cannot)+'</p>':'')
    +(it.caveat?'<p class="caveat">caveat: '+esc(it.caveat)+'</p>':'')
    +form+'<button id="run">run</button><pre id="out"></pre>';
  $('run').onclick=async()=>{
    const params={}; for(const k of Object.keys(it.params||{})){ const v=$('p_'+k).value; if(v) params[k]=v }
    const out=$('out'); out.textContent='...';
    const r=await jpost('/api/query',{tool:it.name,params});
    out.textContent=JSON.stringify(r,null,2);
  };
}
async function loadGrammar(){
  const g=await jget('/api/grammar');
  $('grammar-out').textContent=g.ok?JSON.stringify(g.result,null,2):JSON.stringify(g,null,2);
}
$('tab-db').onclick=()=>{$('tab-db').className='sel';$('tab-grammar').className='';$('cat-wrap').style.display='grid';$('grammar-wrap').style.display='none'};
$('tab-grammar').onclick=()=>{$('tab-grammar').className='sel';$('tab-db').className='';$('tab-audit').className='';$('tab-doctor').className='';$('cat-wrap').style.display='none';$('audit-wrap').style.display='none';$('doctor-wrap').style.display='none';$('grammar-wrap').style.display='block';loadGrammar()};
$('tab-audit').onclick=async()=>{$('tab-audit').className='sel';$('tab-db').className='';$('tab-grammar').className='';$('tab-doctor').className='';$('cat-wrap').style.display='none';$('grammar-wrap').style.display='none';$('audit-wrap').style.display='block';$('doctor-wrap').style.display='none';
  const NL=String.fromCharCode(10);
  const rv=await jget('/api/review');
  const digest=(rv.ok&&rv.counts)?'<p style="margin:4px 0"><b>since '+(rv.since_str?esc(rv.since_str):'the beginning')+':</b> '
    +rv.counts.actions+' raw actions, '+rv.counts.events+' chat events - <button id="mark-reviewed" class="warn">mark reviewed</button></p>'
    +(rv.new_actions||[]).map(e=>esc(e.ts+' '+e.action+' '+e.detail)).join(NL):'';
  const a=await jget('/api/audit?limit=100');
  $('audit-out').textContent=(digest?digest+NL+NL:'')
    +(a.ok?(a.entries.map(e=>e.ts+' '+e.action+' '+e.detail).join(NL)||'(no actions yet)'):JSON.stringify(a));
  const mrb=$('mark-reviewed');
  if(mrb){mrb.onclick=async()=>{
    if(mrb.dataset.armed!=='1'){mrb.dataset.armed='1';mrb.textContent='CONFIRM?';setTimeout(()=>{mrb.dataset.armed='0';mrb.textContent='mark reviewed'},2500);return}
    mrb.dataset.armed='0';mrb.textContent='mark reviewed';
    await jpost('/api/review',{action:'mark'});
    setTimeout(()=>$('tab-audit').onclick(),500);
  };}};
$('tab-doctor').onclick=async()=>{
  $('tab-doctor').className='sel';$('tab-db').className='';$('tab-grammar').className='';$('tab-audit').className='';
  $('cat-wrap').style.display='none';$('grammar-wrap').style.display='none';$('audit-wrap').style.display='none';
  $('doctor-wrap').style.display='block';
  $('doctor-out').textContent='running the sweep... (the bag scan can take a moment)';
  const d=await jget('/api/doctor');
  $('doctor-out').textContent=(d.ok?d.text:JSON.stringify(d));
  $('doctor-out').style.whiteSpace='pre';
};

$('tab-db').onclick=()=>{$('tab-db').className='sel';$('tab-grammar').className='';$('tab-audit').className='';$('tab-doctor').className='';$('cat-wrap').style='grid';$('grammar-wrap').style.display='none';$('audit-wrap').style.display='none';$('doctor-wrap').style.display='none'};

const selBots=new Set(JSON.parse(localStorage.getItem('selBots')||'[]'));
const _saveSel=()=>localStorage.setItem('selBots',JSON.stringify([...selBots]));
document.addEventListener('change',e=>{
  if(e.target&&e.target.classList&&e.target.classList.contains('selbox')){
    e.target.checked?selBots.add(e.target.dataset.name):selBots.delete(e.target.dataset.name);
    _saveSel(); $('batch-count').textContent=selBots.size;
  }
  if(e.target&&e.target.id==='sel-all'){
    document.querySelectorAll('.selbox').forEach(b=>{b.checked=e.target.checked;
      e.target.checked?selBots.add(b.dataset.name):selBots.delete(b.dataset.name);});
    _saveSel(); $('batch-count').textContent=selBots.size;
  }
});
// ---- batch command modal: the toon modal's commands, fired at every
// selected toon, with a fired/waiting list (red=to be issued, yellow=sent,
// green=heard back in the chat stream) beside it.
const batchStatus={};   // name -> pending | sent | replied | failed
const batchFiredAt={};  // name -> ms epoch of the last fire
function evMs(x){ const t=x&&x.ts; if(t==null)return 0;
  if(typeof t==='number')return t*1000;
  const p=Date.parse(t); return isNaN(p)?0:p; }
function renderFired(){
  const el=$('batch-fired'); if(!el)return;
  const names=[...selBots];
  el.innerHTML=names.length?names.map(n=>{
    const st=batchStatus[n]||'pending';
    const col=st==='replied'?'var(--ok)':(st==='sent'?'var(--warn)':'var(--err)');
    return '<div><span style="color:'+col+'">&#9679;</span> '+esc(n)
      +' <span class="note">'+(st==='failed'?'FAILED':st)+'</span></div>';
  }).join(''):'<div class="note">no toons selected</div>';
}
function batchFeedRender(){
  // the batch MIRROR: the main chat stream filtered to the selected toons
  // (same shared feedBuf the toon modal mirrors from - one stream, two views)
  const el=$('batch-feed'); if(!el)return;
  try{
    const rows=feedBuf.filter(x=>{
      if(isProbeNoise(x))return false;
      const t=x.target||'',s=x.sender||'';
      return selBots.has(t)||selBots.has(s);
    }).slice(-60);
    el.innerHTML=rows.length?rows.map(x=>{
      const dir=x.direction==='sent'?'&gt;':'&lt;';
      const who=esc(x.direction==='sent'?(x.target||''):(x.sender||''));
      return '<div>'+esc(evTs(x))+' '+dir+' '+who+': '+esc(x.command||'')+'</div>';
    }).join(''):(feedBuf.length
      ?'<div class="note">no traffic with the selected toons in the recent stream</div>'
      :'<div class="note">the chat stream has not loaded yet</div>');
    el.scrollTop=el.scrollHeight;
  }catch(err){
    el.innerHTML='<p class="err">BATCH MIRROR RENDER FAILED: '+esc(String(err&&err.message||err))+'</p>';
  }
}
async function batchFire(op,extra){
  const bots=[...selBots];
  if(!bots.length)return;
  for(const b of bots){batchStatus[b]='pending';batchFiredAt[b]=Date.now();}
  renderFired();
  if(op==='raw'){
    const r=await jpost('/api/mission',{bot:'ALL',op:'rawall',
      raw:(extra||{}).raw,bots:bots});
    const res=r.results||[];
    for(const x of res) batchStatus[x.bot]=x.status==='sent'?'sent':'failed';
    if(!r.ok&&!res.length) for(const b of bots) batchStatus[b]='failed';
  }else{
    await Promise.all(bots.map(async b=>{
      try{
        const r=await jpost('/api/mission',Object.assign({bot:b,op:op},extra||{}));
        batchStatus[b]=r.ok?'sent':'failed';
      }catch(e){ batchStatus[b]='failed'; }
    }));
  }
  renderFired(); setTimeout(loadOverview,1500);
}
function batchReplyPoll(){
  // green = the bot actually answered: any received stream event from it
  // at/after the last fire time (1.5s slack for clock shape differences)
  if(!$('batch-modal')||$('batch-modal').style.display!=='flex')return;
  let changed=false;
  for(const b of Object.keys(batchFiredAt)){
    const st=batchStatus[b];
    if(st!=='sent'&&st!=='pending')continue;
    const heard=feedBuf.some(x=>x.direction!=='sent'&&x.sender===b
      &&evMs(x)>=batchFiredAt[b]-1500);
    if(heard){batchStatus[b]='replied';changed=true;}
  }
  if(changed)renderFired();
}
setInterval(batchReplyPoll,2000);
let batchDest=null;
async function openBatchModal(){
  const n=selBots.size;
  if(!n){$('batch-out').textContent='select toons first (checkboxes)';return}
  for(const b of selBots) if(!batchStatus[b]) batchStatus[b]='pending';
  const box=$('batch-modal-box');
  box.innerHTML='<h3>command '+n+' selected toon'+(n>1?'s':'')+'</h3>'
    +'<div class="meta">same rails as the per-toon modal - every button fires at ALL selected toons</div>'
    +'<div class="batch-cols">'
    +'<div style="width:190px;flex:none"><b>fired / waiting</b>'
    +'<div class="note" style="font-size:11px;margin-bottom:4px">'
    +'<span style="color:var(--err)">&#9679;</span> to be issued '
    +'<span style="color:var(--warn)">&#9679;</span> sent '
    +'<span style="color:var(--ok)">&#9679;</span> heard back</div>'
    +'<div id="batch-fired" style="max-height:440px;overflow-y:auto"></div></div>'
    +'<div style="flex:1;min-width:360px">'
    +'<div class="sect"><b>existence</b>'
    +'<button id="b-online">bring online</button> '
    +'<button id="b-offline">take offline</button> '
    +'<button id="b-leave">leave party</button></div>'
    +'<div class="sect"><b>raw to all selected</b> (Enter sends; a leading . is a GM line from Leo)'
    +'<div><input id="b-raw" placeholder="whisper text or .playerbots ..." style="width:70%"> '
    +'<button id="b-raw-send" class="warn">send</button> '
    +'<span id="b-raw-out" class="note"></span></div>'
    +'<div style="margin-top:6px"><button id="b-maint">maintenance (repair / junk / reagents)</button> '
    +'<button id="b-status">what are you doing?</button></div></div>'
    +'<div class="sect"><b>missions (destination required)</b>'
    +'<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:6px">'
    +'<input id="b-dest-in" placeholder="destination (game_tele), e.g. BootyBay" style="width:220px">'
    +'<button id="b-dest-search">find</button></div>'
    +'<div id="b-dest-list"></div><div id="b-dest-picked"></div>'
    +'<div style="display:flex;gap:6px;flex-wrap:wrap">'
    +'<button id="b-travel" class="warn" disabled>travel there</button> '
    +'<button id="b-farm" class="warn" disabled>farm there</button> '
    +'<button id="b-vendor" class="warn">vendor (sell here)</button></div></div>'
    +'<div class="sect"><b>rpg (grind pool)</b>'
    +'<div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">'
    +'<select id="b-lvl-track">'
    +'<option value="wotlk">wotlk track (to 80)</option>'
    +'<option value="tbc">tbc track (to 70)</option>'
    +'<option value="vanilla">vanilla track (to 60)</option></select>'
    +'<button id="b-level" class="warn">start rpg (auto zone from level)</button></div></div>'
    +'<div class="sect"><b>states (nc-only presets)</b>'
    +'<div style="display:flex;gap:6px;flex-wrap:wrap">'
    +'<button id="b-gather">gather</button> '
    +'<button id="b-leveling">leveling</button> '
    +'<button id="b-follow">follow</button> '
    +'<button id="b-idle">idle</button> '
    +'<button id="b-standdown" style="background:var(--err)">stand down</button></div></div>'
    +'<div class="sect"><b>chat with selected</b> (live mirror of the chat stream, selected toons only)'
    +'<div id="batch-feed" style="max-height:220px;overflow-y:auto;'
    +'background:#10141a;border:1px solid var(--line);padding:4px;'
    +'font:12px monospace;white-space:pre-wrap"></div></div>'
    +'</div>'
    +'</div>'
    +'<div style="margin-top:10px"><button id="batch-close">close</button> '
    +'<span id="batch-modal-out" class="note"></span></div>';
  $('batch-modal').style.display='flex';
  $('batch-modal').onclick=(e)=>{if(e.target.id==='batch-modal')closeBatchModal()};
  $('batch-close').onclick=closeBatchModal;
  renderFired(); batchFeedRender();
  if(window._batchFeedTimer){clearInterval(window._batchFeedTimer);}
  window._batchFeedTimer=setInterval(batchFeedRender,2500);
  const wire=(id,op,extra)=>{const b=$(id);if(!b)return;
    b.onclick=async()=>{b.disabled=true;const lb=b.textContent;b.textContent='firing...';
      await batchFire(op,typeof extra==='function'?extra():extra);
      b.textContent=lb;b.disabled=false;};};
  wire('b-online','online'); wire('b-offline','offline'); wire('b-leave','leave');
  wire('b-maint','maintenance'); wire('b-status','status'); wire('b-standdown','standdown');
  wire('b-vendor','vendor',()=>({dest:batchDest||''}));
  wire('b-travel','travel',()=>({dest:batchDest||''}));
  wire('b-farm','farm',()=>({dest:batchDest||''}));
  wire('b-level','rpg',()=>({dest:$('b-lvl-track').value||'wotlk'}));
  [['b-gather','gather'],['b-leveling','leveling'],['b-follow','follow'],['b-idle','idle']]
    .forEach(([id,p])=>wire(id,'state',{dest:p}));
  $('b-dest-search').onclick=async()=>{
    const q=await jpost('/api/query',{tool:'get_game_tele',params:{name:$('b-dest-in').value}});
    $('b-dest-list').innerHTML=(q.ok&&q.rows.length)?q.rows.map(r=>'<button class="bdestbtn" data-n="'+esc(r[0])+'">'+esc(r[0])+' (map '+esc(r[1])+')</button>').join(' '):'<span class="err">'+esc((q.error||{}).message||'no match')+'</span>';
    $('b-dest-list').querySelectorAll('.bdestbtn').forEach(b=>b.onclick=()=>{
      batchDest=b.dataset.n;
      $('b-dest-picked').innerHTML='destination: <b style="color:var(--warn)">'+esc(batchDest)+'</b>';
      ['b-travel','b-farm'].forEach(id=>$(id).disabled=false);});
  };
  const rb=$('b-raw-send');
  rb.onclick=async()=>{
    const out=$('b-raw-out'); const raw=$('b-raw').value;
    if(!raw.trim()){out.textContent='type something first';return}
    rb.disabled=true;
    await batchFire('raw',{raw:raw});
    out.textContent='fired to '+selBots.size+' toon(s) - watch the list';
    $('b-raw').value=''; rb.disabled=false;
  };
  $('b-raw').addEventListener('keydown',e=>{if(e.key==='Enter')rb.click();});
}
function closeBatchModal(){$('batch-modal').style.display='none';
  if(window._batchFeedTimer){clearInterval(window._batchFeedTimer);window._batchFeedTimer=null;}}
$('batch-cmd').onclick=openBatchModal;
$('rpgall-go').onclick=async()=>{
  const b=$('rpgall-go'); b.disabled=true;
  const r=await jpost('/api/mission',{bot:'ALL',op:'rpgall',dest:$('rpgall-track').value});
  $('batch-out').textContent=r.ok
    ?('fleet grind ['+r.track+'] started on '+r.toons.length+' sub-'+r.cap+' toons (job '+r.job+' - progress in the audit tab)')
    :('REFUSED: '+((r.error||{}).message||'?'));
  b.disabled=false; setTimeout(loadOverview,2000);
};

async function loadWarnings(){
  let w; try{ w=await jget('/api/warnings') }
  catch(e){
    const el=$('warnings');
    el.innerHTML='<p class="err" style="margin:2px 0">&#9888; BAG SCAN UNREACHABLE: '+esc(String(e.message||e))+' - bags show ? until this clears. This is the error, not a mystery.</p>';
    return;
  }
  bagsData=w.bags||{};
  if(w.ok && !Object.keys(bagsData).length){
    const nerr=(w.scan_errors||[]).length;
    $('warnings').innerHTML='<p class="note" style="margin:2px 0">'
      +'\u26a0 BAG SCAN RETURNED NO DATA for the table (0 toons; '
      +nerr+' scan errors: '+esc(JSON.stringify((w.scan_errors||[]).slice(0,3)))
      +') - the doctor tab runs the same scan; this line is the evidence.</p>'
      +($('warnings').innerHTML||'');
  }
  const el=$('warnings');
  if(!w.ok || !w.warnings.length){ el.innerHTML=''; return }
  const full=w.warnings.filter(x=>x.kind==='bags_full');
  const errs=(w.scan_errors||[]).map(x=>
    '<a href="#" class="warnchip" data-n="'+esc(x.toon)+'"><span class="badge pending" title="'+esc(x.message)+'">'+esc(x.toon)+': bag scan FAILED ('+esc(x.code)+')</span></a>').join(' ');
  const errrow=errs?'<p class="note" style="margin:2px 0" title="these toons can never raise a bag alarm until the scan works">&#9888; '+errs+'</p>':'';
  el.innerHTML=errrow+'<p class="note" style="margin:2px 0">&#9888; '+w.warnings.map(x=>
    '<a href="#" class="warnchip" data-n="'+esc(x.toon)+'"><span class="badge '+(x.kind==='bags_full'?'timeout':'pending')+'" title="'+esc(x.detail)+'">'+esc(x.toon)+': '+esc(x.kind==='bags_full'?'bags FULL - vendor run':'bags nearly full')+'</span></a>').join(' ')
    +(full.length?' <input id="vendorall-town" placeholder="town, e.g. Stormwind" style="width:160px"><button id="vendorall-btn" class="warn">vendor run all '+full.length+'</button>':'')+'</p>';
  el.querySelectorAll('a.warnchip').forEach(a=>a.onclick=(e)=>{e.preventDefault();openModal(a.dataset.n)});
  const vb=$('vendorall-btn');
  if(vb){vb.dataset.label=vb.textContent;vb.onclick=async()=>{
    if(vb.dataset.armed!=='1'){vb.dataset.armed='1';vb.textContent='CONFIRM?';setTimeout(()=>{vb.dataset.armed='0';vb.textContent=vb.dataset.label},3000);return}
    vb.dataset.armed='0';vb.textContent=vb.dataset.label;vb.disabled=true;
    await jpost('/api/mission',{bot:'ALL',op:'vendor_all',dest:$('vendorall-town').value});
    vb.disabled=false;
    setTimeout(loadOverview,1500); setTimeout(loadWarnings,2000);
  };}
}
async function tick(){ await loadOverview() }
tick(); loadCatalogs(); loadWarnings();
// bag scan every 10s (was 30s - InnoDB reads are RAM-instant, 2026-12-04)
// bag scan every 1s (was 10s, before that 30s - the scan now runs in a
// background thread server-side and /api/warnings serves the snapshot,
// so a 1s cadence is free; InnoDB reads are RAM-instant, 2026-12-04/06)
setInterval(tick,5000); setInterval(loadWarnings,1000);
</script></body></html>"""


# -------------------------------------------------------------- sessions ---
SESSIONS = {}
SESSIONS_LOCK = threading.Lock()
COOKIE_NAME = "webgui_session"


def is_loopback(addr):
    return (addr in ("localhost", "::1")
            or (addr.startswith("127.") and addr != "127.255.255.255"))


if AUTH_MODE == "on":
    AUTH_ENABLED = True
elif AUTH_MODE == "off":
    AUTH_ENABLED = False
else:
    AUTH_ENABLED = not is_loopback(BIND)


def new_session():
    tok = secrets.token_urlsafe(32)
    with SESSIONS_LOCK:
        now = time.time()
        for t in [t for t, exp in SESSIONS.items() if exp <= now]:
            del SESSIONS[t]
        SESSIONS[tok] = now + SESSION_TTL
    return tok


def session_valid(tok):
    with SESSIONS_LOCK:
        exp = SESSIONS.get(tok)
    return exp is not None and exp > time.time()


def drop_session(tok):
    with SESSIONS_LOCK:
        SESSIONS.pop(tok, None)


def check_login(user, password):
    ok_u = hmac.compare_digest(str(user or "").encode(), AUTH_USER.encode())
    ok_p = hmac.compare_digest(str(password or "").encode(), AUTH_PASS.encode())
    return ok_u and ok_p and bool(AUTH_PASS)


# -------------------------------------------------------------- server ----
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def reply(self, code, obj, ctype="application/json", headers=()):
        body = (obj if isinstance(obj, bytes) else
                json.dumps(obj).encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        # NEVER let a browser cache the dashboard: the page ships with the
        # code, and a stale page silences every fix that lands (live
        # 2026-11-27: the operator ran the pre-#165 page for a whole
        # session - vendor still asked for a town, bags showed ?, and no
        # refresh fixed it - because the browser kept serving the old
        # HTML). The page is small; fetch it fresh every time.
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def session_token(self):
        c = SimpleCookie()
        c.load(self.headers.get("Cookie") or "")
        m = c.get(COOKIE_NAME)
        return m.value if m else None

    def authed(self):
        if not AUTH_ENABLED:
            return True
        tok = self.session_token()
        return tok is not None and session_valid(tok)

    def do_GET(self):
        if AUTH_ENABLED and not self.authed():
            if self.path.startswith("/api/") or self.path == "/health":
                self.reply(401, {"ok": False,
                                 "error": "not logged in (POST /login first)"})
            elif self.path == "/login":
                self.reply(200, LOGIN_PAGE.encode(), "text/html; charset=utf-8")
            else:
                self.reply(302, b"", "text/plain",
                           headers=(("Location", "/login"),))
            return
        from urllib.parse import parse_qs, urlparse
        parsed = urlparse(self.path)
        q = parse_qs(parsed.query)
        if parsed.path == "/" or parsed.path.startswith("/index.html"):
            self.reply(200, PAGE.encode(), "text/html; charset=utf-8")
        elif parsed.path == "/health":
            self.reply(200, {"ok": True, "service": "web-gui",
                             "interface": INTERFACE, "port": PORT,
                             "tunnel": TUNNEL, "db_search_sock": DB_SOCK,
                             "leo": LEO, "leo_unit": LEO_UNIT,
                             "census_prefix": CENSUS})
        elif parsed.path == "/api/overview":
            self.reply(200, api_overview())
        elif parsed.path == "/api/events":
            self.reply(200, api_events((q.get("after_id") or ["0"])[0],
                                      (q.get("limit") or ["200"])[0]))
        elif parsed.path == "/api/events/wait":
            self.reply(200, api_events_wait((q.get("after_id") or ["0"])[0],
                                            (q.get("timeout") or ["20"])[0],
                                            (q.get("limit") or ["200"])[0]))
        elif parsed.path == "/api/reply":
            self.reply(200, api_reply((q.get("cid") or [""])[0]))
        elif parsed.path == "/api/grammar":
            self.reply(200, api_grammar())
        elif parsed.path == "/api/catalogs":
            self.reply(200, api_catalogs())
        elif parsed.path == "/api/missions":
            self.reply(200, api_missions())
        elif parsed.path == "/api/handplay":
            self.reply(200, api_handplay())
        elif parsed.path == "/api/warnings":
            self.reply(200, api_warnings())
        elif parsed.path == "/api/sweep":
            self.reply(200, api_sweep())
        elif parsed.path == "/api/doctor":
            self.reply(200, api_doctor())
        elif parsed.path == "/api/review":
            self.reply(200, api_review())
        elif parsed.path == "/api/audit":
            self.reply(200, api_audit((q.get("limit") or ["50"])[0]))
        elif parsed.path == "/api/leo":
            self.reply(200, {"ok": True, "queried_at": _now(),
                             "unit": LEO_UNIT, "active": leo_active()})
        else:
            self.reply(404, {"ok": False, "error": "no such path"})

    def do_POST(self):
        if self.path == "/login":
            self.do_login()
            return
        if self.path == "/logout" and AUTH_ENABLED:
            tok = self.session_token()
            if tok:
                drop_session(tok)
            self.reply(200, {"ok": True},
                       headers=((("Set-Cookie",
                                  "%s=deleted; Path=/; Max-Age=0"
                                  % COOKIE_NAME)),))
            return
        if AUTH_ENABLED and not self.authed():
            self.reply(401, {"ok": False,
                             "error": "not logged in (POST /login first)"})
            return
        if self.path not in ("/api/query", "/api/live", "/api/leo",
                            "/api/mission", "/api/abort",
                            "/api/handplay",
                            "/api/review"):
            self.reply(404, {"ok": False, "error": "no such path"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n).decode() or "{}")
        except (ValueError, UnicodeDecodeError) as e:
            self.reply(400, {"ok": False,
                             "error": "bad JSON: %s" % e})
            return
        if self.path == "/api/query":
            resp = api_query(req.get("tool"), req.get("params"))
        elif self.path == "/api/live":
            resp = api_live(req.get("bot"), req.get("query"))
        elif self.path == "/api/abort":
            resp = api_abort()
        elif self.path == "/api/mission":
            resp = api_mission(req.get("bot"), req.get("op"),
                               req.get("dest"), req)
        elif self.path == "/api/handplay":
            resp = api_handplay_set(req.get("toon"), req.get("on") is True)
        elif self.path == "/api/review":
            if req.get("action") == "mark":
                rv = _review_mark()
                _audit("review", "marked reviewed at %s (event_id %d)"
                       % (rv.get("ts_str"), rv.get("event_id", 0)))
                resp = {"ok": True, "queried_at": _now(), "review": rv}
            else:
                resp = api_review()
        else:
            resp = leo_action(req.get("action"))
        self.reply(200, resp)

    def do_login(self):
        if not AUTH_ENABLED:
            self.reply(200, {"ok": True, "note": "loopback bind - no login required"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n).decode() or "{}")
        except (ValueError, UnicodeDecodeError) as e:
            self.reply(400, {"ok": False, "error": "bad JSON: %s" % e})
            return
        if not check_login(req.get("user"), req.get("pass")):
            time.sleep(0.5)
            self.reply(401, {"ok": False, "error": "login failed"})
            return
        tok = new_session()
        self.reply(200, {"ok": True},
                   headers=((("Set-Cookie",
                              "%s=%s; Path=/; HttpOnly; SameSite=Strict" %
                              (COOKIE_NAME, tok))),))


def resolve_lan_addr():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def main():
    global BIND
    if BIND in ("", "0.0.0.0", "::"):
        sys.exit("web-gui: refusing to bind %r - WEB_GUI_BIND needs a SPECIFIC "
                 "address (e.g. 192.168.88.2 or lan), never the wildcard" % BIND)
    if BIND.lower() in ("lan", "auto"):
        addr = resolve_lan_addr()
        if not addr or is_loopback(addr):
            sys.exit("web-gui: WEB_GUI_BIND=lan could not resolve a non-loopback "
                     "address on this host (no route out?); pass an explicit "
                     "address or keep the 127.0.0.1 default")
        BIND = addr
    if AUTH_MODE == "off" and not is_loopback(BIND):
        sys.exit("web-gui: WEB_GUI_AUTH=off with a non-loopback bind (%s) is "
                 "refused - the LAN bind requires the login screen" % BIND)
    if AUTH_ENABLED and not AUTH_PASS:
        sys.exit("web-gui: WEB_GUI_BIND=%s is not loopback and WEB_GUI_PASS "
                 "is not set - the login screen gates the whole GUI (the "
                 "query browser executes real DB reads, and the Leo button "
                 "can stop the session); set WEB_GUI_USER / WEB_GUI_PASS, or "
                 "keep the 127.0.0.1 default and use an SSH tunnel" % BIND)
    if AUTH_ENABLED:
        warn = ("\n" + "!" * 70 + "\n"
                "WARNING: web-gui is bound to %s - NOT loopback.\n"
                "The GUI has no TLS: the login and session cookie cross the \n"
                "network in CLEARTEXT, and behind the login the query browser \n"
                "executes REAL DB reads and the Leo button can stop/start \n"
                "the world session. Anyone who can reach this address and \n"
                "guesses the password can read your roster data.\n"
                "You are responsible for firewalling %s:%d (allow only the \n"
                "trusted LAN segment). Recommended default: keep 127.0.0.1 and \n"
                "ssh -N -L 8766:127.0.0.1:8766 <host> from the laptop.\n"
                + "!" * 70 + "\n") % (BIND, BIND, PORT)
        print(warn, file=sys.stderr)
        print(warn)
    _states_load()
    if POS_POLL > 0:
        threading.Thread(target=_position_loop, daemon=True).start()
        threading.Thread(target=_ai_reset_watcher, daemon=True).start()
    if STATE_POLL > 0:
        threading.Thread(target=_state_keeper, daemon=True).start()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    print("web-gui: http://%s:%d/ (tunnel %s, db-search %s, leo %s [%s], "
          "census prefix %r)" % (BIND, PORT, TUNNEL, DB_SOCK, LEO, LEO_UNIT,
                                 CENSUS))
    srv.serve_forever()


if __name__ == "__main__":
    main()