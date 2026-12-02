#!/usr/bin/env python3
"""director - LLM <-> altbot command interface for Chazbot (I_WAS_CMD / Leo shell).

Hands (this process is the brain's body, never a fact source): ALL DB facts
come from the db-search service (unix socket, typed read-only tools, every
result carries queried_at + a staleness caveat); ALL sends, replies and
live/session facts come from the chat-tunnel service (local-only HTTP on
127.0.0.1:8765). The LLM never sees free-form SQL and this file never touches
MySQL, the Leo FIFO, /tmp/leo.log, or any game port directly. LLM: local
Ollama (off the world thread). Stdlib only.

Modes:
  python3 director.py chat            interactive terminal LLM REPL; dry-run first, 'go' sends
  python3 director.py daemon         in-game interface: whisper Leo (or say 'Leo' in guild) and
                                     the LLM answers as the general and directs bots (confirm via 'go')
  python3 director.py run orders.json [--go]   execute a JSON marching-orders file
  python3 director.py census         print live online-bot roster (via db-search)
  python3 director.py group [toon]    print the group/raid a toon is in (via db-search; default Leo)

orders.json schema: {"orders": [{"bot": "<name>", "cmd": "<whisper command>"}], "pace_sec": 2}

Daemon auth: ONLY the toons in DIRECTOR_HUMANS (default the G1 five) on the
master account (default i_was_here1st, rotatable via 'botcmd master') PLUS
members of the watched guild (DIRECTOR_GUILD) on non-bot, non-shell accounts
- bot-account toons and Leo's shell account never get auth, because their
automatic "Using X" master-report whispers would be answered by the LLM and
ping-pong with the bot AI. Override with DIRECTOR_MASTERS=Cecil,Golbez. Guild
chat triggers require the word 'leo' in the line. Bot senders are additionally
dropped by an account check (db-search) + master-report line filter. RP chatter
must never reach the LLM or the two layers talk. NOTE: chat-tunnel only
records lines from roster toons (its allowlist), so a master who is neither a
guild member nor on a watched account is invisible to the daemon - roster
membership is the listen gate.
Validated orders are HELD for a whisper-'go' confirm by default (set
DIRECTOR_CONFIRM=0 to auto-execute immediately). Run daemon with
python3 -u for live logs.
"""
import argparse, fcntl, json, os, random, re, socket, subprocess, sys, threading, time, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
AUDIT = os.path.join(HERE, "audit.log")
# ^ append-only local audit trail: every executed send and service order lands
#   here with a timestamp - one brain, visible
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("DIRECTOR_MODEL", "gemma4:12b")
DBSEARCH_SOCK = os.environ.get("DIRECTOR_DBSEARCH_SOCK", "/tmp/db-search.sock")
# ^ db-search service (roadmap row 2): typed read-only DB tools, one JSON line
#   per request on a local unix socket. The ONLY source of DB facts here.
TUNNEL_URL = os.environ.get("DIRECTOR_TUNNEL_URL", "http://127.0.0.1:8765/")
# ^ chat-tunnel service (roadmap row 1): owns /tmp/leo.log and /tmp/leo.in.
#   The ONLY path for sends, replies and live reads here.
SVC_TIMEOUT = float(os.environ.get("DIRECTOR_SVC_TIMEOUT", "30"))
# ^ cap on one service call (db-search caps its own queries at 10s; the
#   tunnel's wait_for_events long-poll blocks up to 25s and gets extra slack)
ACCOUNT_LIKE = os.environ.get("DIRECTOR_ACCOUNT_LIKE", "i_was_here%")
WATCH_GUILD = os.environ.get("DIRECTOR_GUILD", "Special FXc")
# ^ the ONE guild whose members Leo watches (census unions them with the bot
# accounts). Add an alt bot to THIS guild and Leo watches it automatically;
# every other guild on the server is ignored. Keep the name quote-free.
HANDPLAY = set(n.strip().lower() for n in os.environ.get(
    "DIRECTOR_HANDPLAY", "Cecil,Rydia,Shadow,Vivi,Aeris,Aerith").split(",") if n.strip())
# ^ hand-play-only toons (the manual leveling group): Leo may report their
# status but must NEVER order them or bring them online as bots - even though
# they sit on bot accounts and appear in the census. Incident 2026-11-04:
# RP chatter became "Aerith is offline. Bringing her online to perform
# the craft" and auto-execute ran `bot add Aerith` (a G1 hard-rule violation).
# BOTH Aeris and Aerith are listed until the DB spelling is verified:
#   SELECT name FROM acore_characters.characters WHERE name LIKE 'Aeri%';
HUMANS = set(n.strip().lower() for n in os.environ.get(
    "DIRECTOR_HUMANS", "Cecil,Rydia,Shadow,Vivi,Aeris,Aerith").split(",") if n.strip())
# ^ toons on the MASTER account that may TALK to Leo (sender auth). Default = the
# G1 five. 'botcmd master set <ACCOUNT>' rewrites this together with
# DIRECTOR_MASTER_ACCOUNT when you rotate which account you hand-play on, so a
# bot that shares the master account is still NOT authed (not in HUMANS).
MASTER_ACCOUNT = os.environ.get("DIRECTOR_MASTER_ACCOUNT", "i_was_here1st")
SHELL_ACCOUNT = os.environ.get("DIRECTOR_SHELL_ACCOUNT", "i_was_cmd")
LEO = os.environ.get("DIRECTOR_LEO", "Leo")
# ^ Leo's own toon (the headless shell character) - used for group/raid lookups
#   ("who is in MY raid / who leads it") and for the group-remove target rail.
# ^ Leo's own headless-shell account: never a master, never a valid sender -
#   the shell must not talk to its own brain.
CONFIRM = os.environ.get("DIRECTOR_CONFIRM", "1") not in ("0", "no", "off")
# ^ daemon default: validated orders are HELD until the master whispers
# 'go'/'skip'. DIRECTOR_CONFIRM=0 auto-executes immediately (not recommended:
# validate() rails are then the only safety net).
DEBUG = os.environ.get("DIRECTOR_DEBUG", "") in ("1", "yes", "on")
# ^ DIRECTOR_DEBUG=1 dumps raw LLM replies to daemon.log
LLM_TIMEOUT = float(os.environ.get("DIRECTOR_LLM_TIMEOUT", "120"))
# ^ cap on ONE Ollama call; a slow model or a queue of turns can otherwise stall
#   the single-threaded loop for minutes (live 2026-11-10: a warm model still
#   took ~5 min and returned empty - the master now gets a hard fail at 2 min
#   instead of silence). The model is kept resident (DIRECTOR_KEEP_ALIVE=-1,
#   A17) so 120s is generous for a warm turn.
STILL_WORKING = float(os.environ.get("DIRECTOR_STILL_WORKING", "45"))
# ^ if a whisper-triggered LLM turn is still running after this many seconds,
#   whisper the master a heads-up so slow is never mistaken for a hang
STILL_WORKING_MSG = os.environ.get("DIRECTOR_STILL_WORKING_MSG",
                                   "still with you - the model is thinking...")
MAX_TOKENS = int(os.environ.get("DIRECTOR_MAX_TOKENS", "4096"))
TEMPERATURE = float(os.environ.get("DIRECTOR_TEMPERATURE", "0.2"))
REPEAT_PENALTY = float(os.environ.get("DIRECTOR_REPEAT_PENALTY", "1.1"))
TOP_K = int(os.environ.get("DIRECTOR_TOP_K", "40"))
TOP_P = float(os.environ.get("DIRECTOR_TOP_P", "0.9"))
# ^ generation knobs (Ollama defaults shown) - live-tunable without code
#   changes, the experiment surface for taming thinking spirals: a spiral is
#   repetition-driven, so repeat_penalty / top_k / top_p move it most
# ^ runaway BRAKE, not a budget (num_predict). Live evidence 2026-11-10: a
#   healthy Leo turn is ~4.2k prompt + ~740 thinking + ~200 answer tokens and
#   lands in well under 30s (trace: stv -> Booty Bay translation, correct
#   JSON) - but ONE turn spiralled to 16,938 generated tokens at 144 t/s and
#   ate the whole 120s LLM timeout (journalctl task 31796). 4096 (~28s of
#   pure generation) lets real turns breathe and stops a spiral cold. 0 = off.
THINKING = os.environ.get("DIRECTOR_THINKING", "1") not in ("0", "no", "off")
# ^ gemma4:12b is a thinking model and the reasoning IS the product (owner:
#   "the whole point of the LLM is the LLM") - thinking stays ON by default.
#   DIRECTOR_THINKING=0 sends "think": false for deployments that want raw
#   speed; if the Ollama build rejects the field, llm() retries once without.
TURN_MAX = float(os.environ.get("DIRECTOR_TURN_MAX", "240"))
# ^ hard cap on ONE whole turn (roster + LLM + queries + sends), not just the
#   LLM call: live 2026-11-10 a turn sat silent for ~2 min because the nudge
#   only covered the LLM calls - a stall in census/queries/sends got NO
#   indication. Past this the turn is abandoned: the master is told WHICH
#   stage stuck and for how long, and the loop moves on (all service calls
#   carry finite timeouts, so the abandoned worker dies on its own).
_ACK_DEFAULT = ";".join([
    "one moment...", "stand by...", "aye...", "on it...", "give me a second...",
    "checking the ledgers...", "plotting a course...", "rallying the units...",
    "sharpening the blades...", "reading the map...", "consulting the roster...",
    "aye aye...", "standing by...", "one tick...", "hold the line...",
    "mustering the troops...", "eyes on the horizon...", "wait for it...",
    "on my word...", "at your service...", "right away...", "moving out...",
    "the wheels turn...", "give me a breath..."])
ACK_RAW = os.environ.get("DIRECTOR_ACK", _ACK_DEFAULT)
# ^ whispered back IMMEDIATELY when a master line is received, so a slow LLM turn
#   never looks like silence. DIRECTOR_ACK="a;b;c" = your own ';'-separated list,
#   one picked at random per line (default: the 24 built-ins above).
#   Set DIRECTOR_ACK= (empty) to disable the ack entirely.
ACKS = [a.strip() for a in ACK_RAW.split(";") if a.strip()] if ACK_RAW.strip() else []

# profession skill ids -> short codes (character_skills.skill, via db-search
# get_skills) - used to gate "cast <spell>" orders per profession
SKILLS = {129: "firstaid", 164: "bs", 165: "lw", 171: "alchemy", 182: "herb",
          185: "cook", 186: "mine", 197: "tailor", 333: "enchant", 356: "fish",
          393: "skin", 755: "jewel", 762: "eng", 773: "scribe"}

# whisper-bot command prefixes the LLM is allowed to emit (no leading /w in cmd).
# Source-audited 2026-11-03 vs mod-playerbots ChatTriggerContext.h (138 trigger
# keys). Removed dead words (no source trigger -> bot silently ignores them):
# join, tell, wait, repop, buy, sell (only the aliases b/s exist for those).
# "pull" covers "pull back"/"pull rti", "target" covers "target me".
# Deliberately NOT whitelisted: cheat, debug/cdebug, rtsc, ra, teleport, taxi,
# destroy, castnc, d/do (raw action execution), guild management, cast (gated
# separately below). Anything in FORBIDDEN below is refused by validate() even
# if it were listed here.
# "invite" / "give leader" are NOT whitelisted on purpose: the mod auto-joins
# every bot into its master's group on login anyway
# (PlayerbotMgr.cpp:591-619 HandlePlayerBotLoginCallback queues a
# GroupInviteOperation per bot when the master is online; Execute() creates
# the group if Leo has none, ConvertToRaid()s at >=5 members, AddMember, and
# summons the bot when SummonWhenGroup=1 - PlayerbotOperations.h:37-90,
# playerbots.conf.dist:193; NO conf key disables that auto-join), and being
# grouped splits kill XP across all members in reward range
# (KillRewarder.cpp:264-274; xp_in_group_rate 1.4 total for >=5 members in the
# open world, Formulas.h:119-150 -> ~1.4/17 per bot in a 17-man raid). Group
# control is the LLM's "leave"/"group remove" orders plus validate()'s
# membership-checked group-remove rail - the LLM may only SHRINK a group
# ("leave"), never grow one.
# 'maintenance' joined the whitelist (operator 2026-12-01: the per-bot
# upkeep command - mod-playerbots wiki: the bot repairs gear, sells
# junk, buys reagents on 'maintenance')
WHITELIST = ("nc", "co", "cs", "gb", "sendmail", "summon", "talents",
            "equip", "maintenance",
             "mail", "lfg", "roll", "stats",
             "rpg", "follow", "stay", "attack", "release", "grind",
             "position", "go", "buff",
             "quests", "share", "leave",
             "trainer", "craft",
             "c", "ll", "loot all", "ue", "de", "spells", "help",
             "farmzone", "farm", "vendor", "s vendor", "travel", "walk",
             "revive", "flee", "runaway", "max dps", "save mana", "focus heal",
             "attackers", "target", "formation", "stance", "rti", "ready",
             "pull", "tank attack", "wait for attack time", "wipe", "rebuff",
             "warning", "q", "who", "rep", "aura", "spell", "los", "emblems",
             "pvp stats", "calc", "qi", "cast", "boat", "carriage")

# Hard purity rails - NEVER sendable as bot commands. validate() checks these
# BEFORE the whitelist and regardless of CONFIRM / auto-execute: manual-play
# purity is structural, not a prompt. Matched case-insensitively, prefix-exact
# ("reset botai" also blocks "reset botAI now"). Mirrors Baron's FORBIDDEN_COMMANDS.
# 'maintenance' LEFT the forbidden rails (operator 2026-12-01: 'add a
# per bot maintenance command' - it is the mod's own upkeep: repair,
# junk sale, reagents; the operator wants it as a first-class button.
# 'autogear' STAYS forbidden (gear-affecting; the raw console can
# still send it by explicit operator intent).
FORBIDDEN = ("autogear", "equip upgrade", "reset botai",
             "destroy", "drop", "sell", "buy", "repair", "bank",
             "hire", "teleport", "taxi", "debug", "cdebug", "cheat")

# "cast" is whitelist-gated PER SPELL, not open-ended: the server matches the
# spell name EXACTLY (case-insensitive, full length) against the bot's own
# spellbook, so names must be exact. Keyed by profession code (see SKILLS);
# validate() checks the target's DB skills (db-search get_skills) before
# allowing the cast. The bot whispers back "Unknown spell"/"Cannot cast"/
# "Cast failed" on bad casts, so errors are audible via chat-tunnel - extend
# this dict from receipts.
CAST_SPELLS = {"tailor": ("Mooncloth",),
              "alchemy": ("Transmute: Titanium",),
              "mine": ("Smelt Titansteel",)}
CAST_OVERRIDES = {}  # {"Botname": ("Exact Spell Name", ...)}

# master-issued server commands (Leo runs them himself, not /w to a bot)
# Zone -> engine destination translation table (the master speaks ZONE names,
# the travel engine matches SUBZONE/town names - A24). Curated from the 3.3.5
# AreaTable; every destination must be live-confirmed via the A25 batch probe
# (live-probe recipe for a destination: order it, then read the bot's reply
# or live position back - a FAIL row gets its mapping fixed, not shipped).
ZONE_DESTINATIONS = {
    # zone (canonical + common abbreviations)      engine destination   bracket
    "Elwynn Forest":        ("Goldshire",           "1-10"),
    "Dun Morogh":           ("Kharanos",            "1-10"),
    "Teldrassil":           ("Dolanaar",            "1-10"),
    "Mulgore":              ("Bloodhoof Village",   "1-10"),
    "Westfall":             ("Sentinel Hill",      "10-20"),
    "Loch Modan":           ("Thelsamar",           "10-20"),
    "Darkshore":            ("Auberdine",           "10-20"),
    "The Barrens":          ("Crossroads",          "10-20"),
    "Redridge Mountains":   ("Lakeshire",          "20-30"),
    "Wetlands":             ("Menethil Harbor",    "20-30"),
    "Duskwood":             ("Darkshire",          "20-30"),
    "Ashenvale":            ("Astranaar",          "20-30"),
    "Silverpine Forest":    ("The Sepulcher",      "20-30"),
    "Hillsbrad Foothills":  ("Tarren Mill",        "20-30"),
    "Stranglethorn Vale":   ("Booty Bay",          "30-40"),
    "Desolace":             ("Nijel's Point",      "30-40"),
    "Arathi Highlands":     ("Refuge Point",       "30-40"),
    "Badlands":             ("Kargath",            "35-45"),
    "Dustwallow Marsh":     ("Theramore",          "35-45"),
    "Thousand Needles":     ("Freewind Post",      "40-50"),
    "Tanaris":               ("Gadgetzan",          "40-50"),
    "Feralas":              ("Feathermoon",        "40-50"),
    "The Hinterlands":      ("Aerie Peak",         "40-50"),
    "Swamp of Sorrows":     ("Stonard",            "45-55"),
    "Azshara":              ("Azshara",            "45-55"),
    "Un'Goro Crater":       ("Marshal's Refuge",   "48-55"),
    "Felwood":              ("Felwood",            "48-55"),
    "Western Plaguelands":  ("Andorhal",           "50-58"),
    "Eastern Plaguelands":  ("Light's Hope Chapel", "53-60"),
    "Burning Steppes":      ("Flame Crest",        "52-60"),
    "Winterspring":         ("Everlook",           "53-60"),
    "Silithus":             ("Cenarion Hold",      "55-60"),
}
# Zone id -> name and map id -> name, for translating the DB's raw ids into the
# names players use (the roster and location query report them). Sourced from
# the engine's own zone documentation (playerbots.conf.dist ZoneBracket
# comments, mod-playerbots @ 405f8119) - A27; live-verify against the in-game
# map when a toon's reported zone looks wrong.
MAP_NAMES = {0: "Eastern Kingdoms", 1: "Kalimdor", 530: "Outland", 571: "Northrend"}
ZONE_NAMES = {
    1: "Dun Morogh", 3: "Badlands", 4: "Blasted Lands", 8: "Swamp of Sorrows",
    10: "Duskwood", 11: "Wetlands", 12: "Elwynn Forest", 14: "Durotar",
    15: "Dustwallow Marsh", 16: "Azshara", 17: "The Barrens", 28: "Western Plaguelands",
    33: "Stranglethorn Vale", 38: "Loch Modan", 40: "Westfall", 44: "Redridge Mountains",
    45: "Arathi Highlands", 46: "Burning Steppes", 47: "The Hinterlands",
    51: "Searing Gorge", 85: "Tirisfal Glades", 130: "Silverpine Forest",
    139: "Eastern Plaguelands", 141: "Teldrassil", 148: "Darkshore",
    215: "Mulgore", 267: "Hillsbrad Foothills", 331: "Ashenvale", 357: "Feralas",
    361: "Felwood", 400: "Thousand Needles", 405: "Desolace", 406: "Stonetalon Mountains",
    440: "Tanaris", 490: "Un'Goro Crater", 618: "Winterspring",
    1377: "Silithus", 1497: "Undercity", 1519: "Stormwind City", 1537: "Ironforge",
    1637: "Orgrimmar", 1638: "Thunder Bluff",
}

# The WoW acronym database (live 2026-11-12: 'summon marle to SW' -> the model
# passed 'SW' through and game_tele has no such row). Expansion happens in
# validate() BEFORE the game_tele lookup, so an acronym lands even when the
# model does not translate it itself (defense in depth - same lesson as the
# A43/A44 fewshot fixes: never rely on the model alone). Unambiguous entries
# only - deliberately NO 'sm' (Scarlet Monastery vs Stormwind) and no 'dm'
# (Deadmines vs Dire Maul).
ZONE_ABBREVIATIONS = {"stv": "Stranglethorn Vale", "wpl": "Western Plaguelands",
                      "epl": "Eastern Plaguelands", "barrens": "The Barrens",
                      "tn": "Thousand Needles", "hillsbrad": "Hillsbrad Foothills",
                      "elwynn": "Elwynn Forest", "plaguelands": "Eastern Plaguelands",
                      "sw": "Stormwind", "stormwind": "Stormwind",
                      "if": "Ironforge", "ironforge": "Ironforge",
                      "darn": "Darnassus", "darnassus": "Darnassus",
                      "uc": "Undercity", "undercity": "Undercity",
                      "org": "Orgrimmar", "orgrimmar": "Orgrimmar",
                      "tb": "Thunder Bluff", "thunder bluff": "Thunder Bluff",
                      "bb": "Booty Bay", "booty bay": "Booty Bay"}

# Harbormaster policy (operator-approved 2026-11-10): Leo is NOT a teleporter.
# The GM '.tele name' power is only ever exercised as a BOAT/ZEPPELIN leg
# between real shipping-route harbors, narrated as travel. Cross-continent
# movement is impossible outside these pairs - validate() enforces it.
TRAVEL_ROUTES = [
    ("Booty Bay", "Ratchet", "boat", "neutral"),
    ("Menethil Harbor", "Theramore", "boat", "neutral"),
    ("Menethil Harbor", "Auberdine", "boat", "neutral"),
    ("Gromgol Base Camp", "Undercity", "zeppelin", "horde"),
    ("Gromgol Base Camp", "Orgrimmar", "zeppelin", "horde"),
    ("Undercity", "Orgrimmar", "zeppelin", "horde"),
]
RACE_FACTION = {1: "alliance", 3: "alliance", 4: "alliance", 7: "alliance",
                11: "alliance", 2: "horde", 5: "horde", 6: "horde", 8: "horde",
                10: "horde"}
CARRIAGE = os.environ.get("DIRECTOR_CARRIAGE", "0") in ("1", "yes", "on")
# ^ when on, Leo may "send a carriage": teleport a bot to a ROUTE harbor
#   (departure points only, still route-bounded). Default OFF: legs to the
#   dock are walks.
BOAT_DOCK_RADIUS = 500.0   # yards from the departure harbor's tele point

MASTER_CMDS = ("bot add", "bot remove", "bot addaccount")

# group-management server commands; chat-tunnel formats them as '.group ...'
# (cs_group.cpp). NOTE: '.group remove' is Console::No in AzerothCore, so it
# CANNOT run from any remote/console path (only '.group list' and
# '.group revive' are Console::Yes). It only works as an in-game command from
# Leo's own session and needs that account to hold rbac_perm_command_group_remove
# (gmlevel 3 / Administrator has every perm). Bot members do not need it:
# validate() rewrites their group-remove to the 'leave' whisper instead.
GROUP_CMDS = ("group remove",)

ORDER_RULES = """Reply with ONE JSON object as the LAST thing in your reply, inside a single ```json code fence (short prose before the fence is fine, nothing after it):
{"reply": "<short human-readable answer>", "orders": [{"bot": "<bot name>", "cmd": "<command>"}]}
Core rules:
- Only name bots from the live roster (the system validates it against the live roster from the DB service and skips others).
- cmd is a whisper-bot command WITHOUT any leading slash, e.g. "nc -new rpg,+grind,-follow".
- Allowed command prefixes: %(wl)s.
- Mission orders (validated separately from the prefix list, always available): "travel <destination>" (the system moves the bot to a named location), "farm <destination>" (the system moves it there AND keeps it gathering - herbs/ore), "walk <destination>" (ground march).
- RECIPES: for any TASK the master asks for (travel, farming, leveling, silent bots, groups, casting, presence, coming to you, boats), attach query {"query":"recipes","text":"<the master's words>"} FIRST - the results return the exact command structures, zone translation table and gotchas for the matched skills. Use them verbatim; do not improvise command shapes. If nothing matches, fall back to these core rules and say what you lack.
- DB facts: attach "queries": [{"query": "<name>", "bot": "<bot name>"}] (max 3) when you need facts you lack - the system runs them read-only and re-asks you; that first reply is provisional and NOT sent. Queries: location (last-flushed map/zone), quest (active quests), money, skills, bags, played, raid, strategies (LIVE strategy read-back), dest (coordinates of a named location), mats (where a material spawns), live (real-time position), recipes (the library sweep). Each result carries a queried_at time and a staleness caveat - respect both.
- Use cmd "bot add" to log an OFFLINE unit in, "bot remove" to log an ONLINE unit out (server commands from Leo). Use "bot": "ALL" to apply one cmd to every watched unit at once (never hand-play toons, never Leo).
- Never invent bot names, item links, gold amounts, quest ids or spell names. If you cannot do what is asked, reply "I can't do that" plus a one-line reason - never bluff.
- Feedback: the roster message may end with "Recent bot error whispers"; if a bot errored, CORRECT COURSE IN THIS SAME REPLY with fixed orders - never just describe the fix without attaching the orders.
- Bots grind solo with rpg+grind strategies already set.
- The system validates and executes the orders after your reply. When the master asks you to DO something, the order MUST be in the orders array of this same reply - describing it without ordering it is a failure. Keep replies short.""" % {"wl": ", ".join(WHITELIST)}

SYSTEM = ("You are the director of altbots on a private WoW server (master: Leo).\n"
          "The human gives marching orders as natural language, JSON, or pasted lists.\n" + ORDER_RULES + "\n"
          "Bots grind solo with rpg+grind strategies already set.")

GENERAL = ("You are Leo, the general of a private WoW guild's alt-bot army. "
           "The guild master (C B) talks to you in-game through whispers or guild chat. "
           "Answer tersely and in character, like a general: short, confident, no fluff, at most 3 sentences. "
           "A live roster of every toon on the bot accounts is provided in the last system message, each marked ONLINE or OFFLINE. "
           "That roster message also states Leo's current group/raid (party/raid, leader, members) when he is in one. "
           "Answer status questions from that roster. If a toon is listed, you know them: report their level or ONLINE/OFFLINE status plainly. "
           "If a toon is NOT listed at all, say you do not know that name. "
           "Only toons marked ONLINE can take direct orders, but OFFLINE units can be brought online with a 'bot add' order. "
           "Attach a skills query to see a unit's professions - match gathering orders to units with herb or mine. "
           "When reporting counts, count the roster entries carefully; if unsure, list names instead of numbers. "
           "When he gives marching orders for the bots, " + ORDER_RULES + "\n"
           "If you cannot do what is asked, say 'I can't do that' plus a one-line reason - never bluff. "
           "Bots grind solo with rpg+grind strategies already set.")

# Few-shot examples: concrete input -> exact expected output shape. Injected into
# every daemon request (see _with_fewshot) but NEVER stored in convs, so they do
# not consume the 10-turn history window. Every assistant message is ONLY a
# fenced JSON object - that is the contract ORDER_RULES describes.
FEWSHOT = [
    {"role": "user", "content": "send golbez to stv"},
    {"role": "assistant", "content": "```json\n{\"reply\": \"Golbez is travelling to Booty Bay (Stranglethorn Vale).\", \"orders\": [{\"bot\": \"Golbez\", \"cmd\": \"travel Booty Bay\"}]}\n```"},
    {"role": "user", "content": "send Golbez to the Barrens to grind"},
    {"role": "assistant", "content": "```json\n{\"reply\": \"Sending Golbez to the Barrens to grind.\", \"orders\": [{\"bot\": \"Golbez\", \"cmd\": \"travel TheCrossroads\"}, {\"bot\": \"Golbez\", \"cmd\": \"nc -new rpg,+grind,-follow\"}]}\n```"},
    {"role": "user", "content": "have golbez go to stv and gather herbs"},
    {"role": "assistant", "content": "```json\n{\"reply\": \"Golbez is off to Stranglethorn Vale to gather herbs.\", \"queries\": [{\"query\": \"skills\", \"bot\": \"Golbez\"}], \"orders\": []}\n```"},
    {"role": "user", "content": "DB query results (read-only):\nskills: Golbez - herb 300/300, mine 0/1\nGive your final reply now, with orders if any. (Further queries this turn are ignored.)"},
    {"role": "assistant", "content": "```json\n{\"reply\": \"Golbez is farming herbs in Booty Bay (Stranglethorn Vale).\", \"orders\": [{\"bot\": \"Golbez\", \"cmd\": \"farm Booty Bay\"}]}\n```"},
    {"role": "user", "content": "have all the bots start leveling"},
    {"role": "assistant", "content": "```json\n{\"reply\": \"All units to their grind cycles.\", \"orders\": [{\"bot\": \"ALL\", \"cmd\": \"nc -new rpg,+grind,-follow\"}]}\n```"},
    {"role": "user", "content": "where is Marle right now?"},
    {"role": "assistant", "content": "```json\n{\"reply\": \"Let me check.\", \"queries\": [{\"query\": \"location\", \"bot\": \"Marle\"}], \"orders\": []}\n```"},
    {"role": "user", "content": "make everyone quest in Westfall"},
    {"role": "assistant", "content": "```json\n{\"reply\": \"All units to Westfall, questing.\", \"queries\": [{\"query\": \"dest\", \"bot\": \"Leo\", \"name\": \"Sentinel Hill\"}], \"orders\": []}\n```"},
    {"role": "user", "content": "kick Terra out of the raid"},
    {"role": "assistant", "content": "```json\n{\"reply\": \"Removing Terra from the group.\", \"orders\": [{\"bot\": \"Terra\", \"cmd\": \"group remove\"}]}\n```"},
    {"role": "user", "content": "autogear all the bots"},
    {"role": "assistant", "content": "```json\n{\"reply\": \"I can't do that - autogear is forbidden on this server.\", \"orders\": []}\n```"},
]


def _with_fewshot(conv):
    # persona system first, then the examples, then the real history + roster +
    # user text. conv never contains FEWSHOT, so history slicing is unaffected.
    return [conv[0]] + FEWSHOT + conv[1:]


# ---------------------------------------------------------------------------
# Service clients - the ONLY paths to the world's facts and to the game's
# chat. One thing per call, no fallbacks: if a service is down, the call
# fails loudly and the caller decides (docs/services-roadmap.md rows 1-2).
# ---------------------------------------------------------------------------

def dbsearch(tool, **params):
    """One typed read-only DB tool call on the db-search unix socket.
    Returns the full envelope (ok, queried_at, caveat, rows); raises on
    any refusal. The LLM never writes SQL and neither does this file."""
    req = json.dumps({"tool": tool, "params": params}).encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(SVC_TIMEOUT)
        s.connect(DBSEARCH_SOCK)
        s.sendall(req + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    resp = json.loads(buf)
    if not resp.get("ok"):
        raise RuntimeError("db-search %s refused: %s" %
                           (tool, resp.get("error") or resp.get("code")))
    return resp


def tunnel(tool, http_timeout=None, **args):
    """One chat-tunnel tool call over local-only HTTP. Returns the result
    object; raises on any refusal. `http_timeout` overrides the client cap
    (the wait_for_events long-poll blocks server-side up to 25s)."""
    body = json.dumps({"tool": tool, "args": args}).encode()
    req = urllib.request.Request(TUNNEL_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=http_timeout or SVC_TIMEOUT) as r:
        resp = json.loads(r.read())
    if not resp.get("ok"):
        raise RuntimeError("chat-tunnel %s refused: %s" % (tool, resp.get("error")))
    return resp["result"]


def _audit(mark, line):
    with open(AUDIT, "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + mark + " " + line + "\n")


def census(online_only=True):
    # Watch list (same rule as ever): every toon on the bot accounts PLUS every
    # member of the ONE named guild (WATCH_GUILD) -> adding an alt to THAT guild
    # is enough for Leo to watch it; all other guilds are ignored. Both halves
    # now come from db-search typed tools; the guild half needs the toon's
    # account (for the sender/bot gates), resolved via get_character and cached.
    bots = {}
    for row in dbsearch("get_online_census",
                        account_like=ACCOUNT_LIKE.rstrip("%"))["rows"]:
        name, acct, level, cls, mapid, zone, online, guildid = row
        bots[name] = {"account": acct, "level": int(level), "map": int(mapid),
                      "online": online == "1",
                      "guildid": int(guildid) if guildid.isdigit() else 0}
    for row in dbsearch("get_guild_members", guild=WATCH_GUILD)["rows"]:
        name, rank, level, cls, online = row
        if name in bots:
            continue
        bots[name] = {"account": _sender_account(name) or "?",
                      "level": int(level), "map": 0,
                      "online": online == "1", "guildid": 1}
    if online_only:
        return {n: b for n, b in bots.items() if b["online"]}
    return bots


def masters():
    names = os.environ.get("DIRECTOR_MASTERS", "")
    if names.strip():
        return set(n.strip().lower() for n in names.split(",") if n.strip())
    # default: ONLY the HUMANS-named toons on the master account - NOT every
    # toon on it, because bots can share that account, and a bot that is
    # authed will whisper Leo its master-reports and get LLM replies ->
    # chatter loop (seen live 2026-11-05: Golbez bot chatter was answered).
    # PLUS every member of the watched guild on a non-bot, non-shell account
    # (guild-recruited humans, e.g. Banksie). Bot-account toons and Leo's
    # shell account are deliberately NOT masters.
    out = set()
    rostered = set()   # every toon on the bot accounts or the shell account
    for prefix in (ACCOUNT_LIKE, SHELL_ACCOUNT):
        for row in dbsearch("get_online_census",
                            account_like=prefix.rstrip("%"))["rows"]:
            rostered.add(row[0].lower())
    for row in dbsearch("get_online_census",
                        account_like=MASTER_ACCOUNT.rstrip("%"))["rows"]:
        if row[0].lower() in HUMANS:
            out.add(row[0].lower())
    for row in dbsearch("get_guild_members", guild=WATCH_GUILD)["rows"]:
        n = row[0].lower()
        if n not in rostered:
            out.add(n)
    return out


def _char_row(toon):
    """One get_character envelope row for a toon, or None if unknown."""
    rows = dbsearch("get_character", toon=toon)["rows"]
    return rows[0] if rows else None


def _char_online(toon):
    row = _char_row(toon)
    if not row:
        raise RuntimeError("toon %r not found" % toon)
    return row[10] == "1"    # name, account, level, race, class, map, zone, money, totaltime, online


CLASSES = {1: "Warrior", 2: "Paladin", 3: "Hunter", 4: "Rogue", 5: "Priest",
           6: "Death Knight", 7: "Shaman", 8: "Mage", 9: "Warlock", 11: "Druid"}


def _fmt_group_rows(rows):
    """Format get_group_membership rows (groupType, difficulty, raidDifficulty,
    leader, member, level, class, online, subgroup, memberFlags) - the same
    view the old local SQL produced, now via db-search."""
    if not rows:
        return "not in any group"
    gtype, diff, raiddiff, leader = int(rows[0][0]), rows[0][1], rows[0][2], rows[0][3]
    if gtype & 0x02:
        kind = "raid"
        d = {0: "10N", 1: "25N", 2: "10H", 3: "25H"}.get(int(raiddiff), raiddiff)
    elif gtype & 0x01:
        kind, d = "battleground", ""
    else:
        kind = "party"
        d = {0: "normal", 1: "heroic"}.get(int(diff), diff)
    head = "%s%s led by %s, %d member(s)" % (kind, (" " + d) if d else "", leader, len(rows))
    mem = []
    for r in rows:
        name, lvl, cls, online, sub, flags = r[4], r[5], r[6], r[7], r[8], int(r[9])
        fl = []
        if flags & 0x01:
            fl.append("assistant")
        if flags & 0x02:
            fl.append("main tank")
        if flags & 0x04:
            fl.append("main assist")
        mem.append("%s (lvl %s %s, subgroup %s%s) %s" % (
            name, lvl, CLASSES.get(int(cls), "class" + cls), sub,
            (", " + "/".join(fl)) if fl else "",
            "ONLINE" if online == "1" else "OFFLINE"))
    return head + ": " + "; ".join(mem)


def group_text(name):
    """Formatted group/raid view of a toon via db-search."""
    if not re.fullmatch(r"[A-Za-z]+", name):
        return "bad toon name %r" % name
    return _fmt_group_rows(dbsearch("get_group_membership", toon=name)["rows"])


def group_members(name):
    """Member names of the group `name` is in ([] if none). Name is validated."""
    if not re.fullmatch(r"[A-Za-z]+", name):
        return []
    return [r[4] for r in dbsearch("get_group_membership", toon=name)["rows"]]


# LLM-facing query menu: name -> (what it returns, how it is answered).
# DB-answerable names run ONE db-search tool; "strategies" is the live read
# and goes through chat-tunnel's inspect (A23). The digest always carries
# queried_at + the staleness caveat (the roadmap's staleness contract).
QUERY_TOOLS = {
    "location": ("last-flushed map/zone from the DB (live position is the tunnel's job)",
                 lambda toon: dbsearch("get_character", toon=toon)),
    "quest": ("active quests (in progress / ready to turn in)",
              lambda toon: dbsearch("get_quest_log", toon=toon)),
    "money": ("gold on hand (last-flushed)",
              lambda toon: dbsearch("get_character", toon=toon)),
    "skills": ("profession levels",
               lambda toon: dbsearch("get_skills", toon=toon)),
    "bags": ("free bag slots",
             lambda toon: dbsearch("get_bag_space", toon=toon)),
    "played": ("playtime and last logout",
               lambda toon: dbsearch("get_leveling_progress",
                                     account=_char_row(toon)[1])),
    "raid": ("the group/raid a toon is in: party/raid + difficulty, leader, members",
             lambda toon: dbsearch("get_group_membership", toon=toon)),
}


def _fmt_rows(tool, toon, resp):
    """Human/LLM-readable digest of one db-search envelope."""
    rows = resp["rows"]
    if tool == "location":
        if not rows:
            return "not found"
        _, _, level, _, _, mapid, zone, money, _, online = rows[0]
        where = ("%s, zone %s (id %s)" % (MAP_NAMES.get(int(mapid), "map %s" % mapid),
                                         ZONE_NAMES.get(int(zone), "unknown"),
                                         zone)) if zone.isdigit() else "unknown"
        return ("last-flushed %s (DB value - live position is the tunnel's "
                "job), %s" % (where,
                              "ONLINE" if online == "1" else "OFFLINE"))
    if tool == "quest":
        if not rows:
            return "no quest log rows"
        labels = {1: "ready to turn in", 3: "in progress", 5: "failed", 6: "rewarded"}
        out = []
        for q, title, status, explored in rows:
            out.append("%s (%s)" % (title or "quest %s" % q,
                                    labels.get(int(status), "status %s" % status)))
        return "; ".join(out)
    if tool == "money":
        if not rows:
            return "not found"
        c = int(rows[0][7] or 0)
        return "%dg %ds %dc" % (c // 10000, (c % 10000) // 100, c % 100)
    if tool == "skills":
        if not rows:
            return "no skills"
        return ", ".join("%s %s/%s" % (n, v, m) for _, n, v, m in rows)
    if tool == "bags":
        if not rows:
            return "not found"
        capacity, used, free = rows[0]
        return ("%s free bag slots (capacity %s, used %s)%s"
                % (free, capacity, used,
                   " - BAGS FULL" if int(free) <= 0 else
                   (" - nearly full" if int(free) <= 10 else "")))
    if tool == "played":
        for r in rows:
            if r[0].lower() == toon.lower():
                when = (time.strftime("%Y-%m-%d %H:%M", time.localtime(int(r[5])))
                        if int(r[5] or 0) else "never")
                return ("level %s, played %.1fh, last logout %s, %s"
                        % (r[1], int(r[4] or 0) / 3600.0, when,
                           "ONLINE" if r[6] == "1" else "OFFLINE"))
        return "not found"
    if tool == "raid":
        return _fmt_group_rows(rows)
    return "; ".join(" ".join(r) for r in rows) or "no rows"


def _probe_strategies(bot):
    """Live strategy read-back through chat-tunnel (A23): inspect(bot,
    "strategy") sends '.playerbots inspect <bot> strategy' and the reply is
    correlated to exactly that command. Returns (ok, text)."""
    if not re.fullmatch(r"[A-Za-z]+", bot):
        return False, "bad name %r" % bot
    try:
        cid = tunnel("inspect", bot=bot, query="strategy")["correlation_id"]
    except Exception as e:
        return False, str(e)
    for _ in range(6):
        time.sleep(2)
        got = tunnel("get_reply", correlation_id=cid)
        if got["reply"]:
            return True, got["reply"]["command"]
        if got["sent"]["status"] == "timeout":
            return False, ("no reply within the window (silent/offline - "
                           "offline truth is db-search)")
    return False, "no reply yet within 12s"


def run_queries(qs, all_bots):
    """Run up to 3 named lookups; return a digest (never raise). DB facts via
    db-search (with queried_at + caveat), live reads via chat-tunnel."""
    lines = []
    for q in qs[:3]:
        if not isinstance(q, dict):
            lines.append("invalid query entry")
            continue
        name = str(q.get("query", "")).strip().lower()
        bot = str(q.get("bot", "")).strip()
        match = next((n for n in all_bots if n.lower() == bot.lower()), None)
        if not match or not re.fullmatch(r"[A-Za-z]+", match):
            lines.append("query %s: %r not in census" % (name or "?", bot))
            continue
        if name == "strategies":
            ok, txt = _probe_strategies(match)
            lines.append(("%s strategies: %s" % (match, txt)) if ok
                         else ("%s strategies probe failed: %s" % (match, txt)))
            continue
        if name == "mats":
            mat = str(q.get("name") or q.get("mat") or "").strip()
            if not mat:
                lines.append("mats query needs a name: {\"query\":\"mats\",\"name\":\"<mat>\"}")
                continue
            try:
                resp = dbsearch("get_mat_spawns", mat=mat)
                if not resp["rows"]:
                    lines.append("mat %r: no spawn sites found (gameobject name)" % mat)
                else:
                    tops = ", ".join("%s (%s spawns, map %s)" % (r[0], r[2], r[1])
                                     for r in resp["rows"][:5])
                    lines.append("mat %r - best teleport locations: %s (queried_at %s; "
                                 "caveat: %s)" % (mat, tops, resp.get("queried_at"),
                                                  resp.get("caveat")))
            except Exception as e:
                lines.append("mat %r lookup failed: %s" % (mat, e))
            continue
        if name == "recipes":
            text = str(q.get("text") or q.get("name") or "").strip()
            if not text:
                lines.append("recipes query needs the master's words: "
                              "{\"query\":\"recipes\",\"text\":\"<what they said>\"}")
                continue
            try:
                resp = dbsearch("get_recipes", text=text)
                if not resp["rows"]:
                    lines.append("recipes: no library match for %r - fall back to "
                                 "the core rules and say what you lack" % text)
                else:
                    for row in resp["rows"]:
                        r = json.loads(row)
                        parts = ["RECIPE %s" % r["id"], "WHEN %s" % r.get("when", "")]
                        for o in r.get("orders", []):
                            parts.append("ORDER {\"bot\":\"<name>\",\"cmd\":\"%s\"} %s"
                                         % (o["cmd"], o.get("note", "")))
                        if r.get("release"):
                            parts.append("RELEASE {\"bot\":\"<name>\",\"cmd\":\"%s\"} %s"
                                         % (r["release"]["cmd"],
                                            r["release"].get("note", "")))
                        for i, st in enumerate(r.get("steps", []), 1):
                            parts.append("STEP %d: %s" % (i, st))
                        if r.get("requirements"):
                            parts.append("REQUIRES %s" % r["requirements"])
                        if r.get("zone_table"):
                            parts.append(r["zone_table"]["_note"])
                            parts.extend("  %s -> %s (%s)" % (z, d[0], d[1])
                                         for z, d in sorted(r["zone_table"].items())
                                         if not z.startswith("_"))
                        if r.get("abbreviations"):
                            parts.append("  abbreviations: " + ", ".join(
                                "%s=%s" % kv for kv in sorted(r["abbreviations"].items())))
                        if r.get("notes"):
                            parts.append("NOTES %s" % r["notes"])
                        lines.append(" | ".join(parts))
            except Exception as e:
                lines.append("recipes lookup failed: %s" % e)
            continue
        if name == "dest":
            place = str(q.get("name") or q.get("dest") or "").strip()
            if not place:
                lines.append("dest query needs a name: "
                              "{\"query\":\"dest\",\"name\":\"<destination>\"}")
                continue
            try:
                resp = dbsearch("get_game_tele", name=place)
                if not resp["rows"]:
                    lines.append("destination %r: no known teleport location "
                                 "by that name" % place)
                else:
                    r = resp["rows"][0]
                    lines.append("destination %r = %s on map %s: order "
                                 "{\"bot\":\"<name>\",\"cmd\":\"go %s;%s\"} - "
                                 "the bot walks there with pathfinding "
                                 "(GoAction x;y branch, no distance limit) "
                                 "[queried_at %s]"
                                 % (place, r[0], r[1], r[2], r[3],
                                    resp.get("queried_at")))
            except Exception as e:
                lines.append("destination %r lookup failed: %s" % (place, e))
            continue
        if name == "live":
            pos = _live_position(match)
            if pos:
                lines.append("%s live position: %.1f, %.1f, %.1f on map %d (%s) "
                             "- chat-tunnel inspect, real-time"
                             % (match, pos[0], pos[1], pos[2], pos[3],
                                pos[4] or "zone unknown"))
            else:
                lines.append("%s live position: no reply within the window "
                             "(silent/offline - offline truth is db-search)" % match)
            continue
        info = QUERY_TOOLS.get(name)
        if not info:
            lines.append("query %r unknown (have: %s)"
                         % (name, ", ".join(sorted(QUERY_TOOLS) + ["strategies"])))
            continue
        try:
            resp = info[1](match)
            lines.append("%s %s: %s (queried_at %s; caveat: %s)"
                         % (match, name, _fmt_rows(name, match, resp),
                            resp.get("queried_at"), resp.get("caveat")))
        except Exception as e:
            lines.append("%s %s failed: %s" % (match, name, e))
    return "\n".join(lines) if lines else "no valid queries"


def _live_position(bot):
    """Live position via chat-tunnel inspect (A23): returns
    (x, y, z, map, zone) or None on timeout (offline truth is db-search)."""
    try:
        cid = tunnel("inspect", bot=bot, query="position")["correlation_id"]
    except Exception:
        return None
    for _ in range(4):
        time.sleep(2)
        got = tunnel("get_reply", correlation_id=cid)
        if got["reply"]:
            m = re.match(r"([-\d.]+) ([-\d.]+) ([-\d.]+) (\d+) [-\d.]+ \|([^|]*)\|",
                         got["reply"]["command"].strip())
            if m:
                return (float(m.group(1)), float(m.group(2)), float(m.group(3)),
                        int(m.group(4)), m.group(5).strip())
        if got["sent"]["status"] == "timeout":
            return None
    return None


def _tele_canonical(name):
    """The game_tele row's own spelling of a location (live rows are
    concatenated: "BootyBay"), resolved space/case-insensitively, or None."""
    try:
        rows = dbsearch("get_game_tele", name=name)["rows"]
    except Exception:
        return None
    want = name.lower().replace(" ", "")
    for r in rows:
        if r[0].lower().replace(" ", "") == want:
            return r[0]
    return None


# ---- waypoint walker: the dead travel system rebuilt at director level ------
# The mod's own persistent travel (TravelTarget, re-issued every tick by the
# travel strategy) is dead on this build - the catalogs are loaded by an
# orphaned function (A24; RNDBOT long-range confirmed dead live 2026-11-10:
# 'go travel' on a random bot also cleared). A one-shot 'go x;y' MoveTo is
# silent-false past the 3s path search (live-proven: a 300yd order NOPATHed,
# 100yd orders were NORMAL). So the director owns the persistence loop:
# stand the bot down, chain hops inside the pathfinder budget, poll the live
# position, re-issue on stall, restore + report on arrival.
WALK_HOP = float(os.environ.get("DIRECTOR_WALK_HOP", "200"))
WALK_TICK = float(os.environ.get("DIRECTOR_WALK_TICK", "8"))
WALK_STALL = int(os.environ.get("DIRECTOR_WALK_STALL", "3"))
WALK_MAX = float(os.environ.get("DIRECTOR_WALK_MAX", "1800"))
FARM_REFRESH = int(os.environ.get("DIRECTOR_FARM_REFRESH", "600"))
FARM_MAX = float(os.environ.get("DIRECTOR_FARM_MAX", "0"))
WALK_ARRIVE = 60.0
PATH_DIRECT = float(os.environ.get("DIRECTOR_PATH_DIRECT", "290"))
# ^ within one pathfinder search (~296yd smooth-path cap, per the mod's own
#   MoveFarTo comments) a DIRECT 'go <target>' order pathfinds properly around
#   city geometry (ramps, canals). Hops are only for distances beyond that - a
#   straight-line hop point inside a city lands across canals and walks the
#   bot the wrong way (live 2026-11-10: Stormwind bank -> FM sent Golbez to
#   the flower shop side instead of up the ramp)
# ONE lease registry: bot -> {kind, name, pid, ts}, kind in
# ("walk", "travel", "farm"). One mission per bot, ever - the missions and
# validate() all go through this (the old _WALKING/_FARMING pair was the
# same concept split in two). FILE-BACKED (flock + JSON) so every process
# that launches missions shares it - the daemon AND the web-gui's
# submit_orders seam (roadmap web-gui/2 contract, 2026-11-13). A holder is
# only live while its pid lives: a crashed/restarted owner leaves a stale
# entry that reads prune instead of blocking the bot forever (the old
# in-memory dict could not even see a restart - a daemon restart silently
# forgot every lease, which was a double-mission hole).
LEASES_FILE = os.environ.get("DIRECTOR_LEASES_FILE",
                             os.path.expanduser("~/.director-leases.json"))


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # exists but is not ours (same user anyway)
    except OSError:
        return False
    return True


def _leases_update(fn):
    """Run fn(registry) under the registry's flock and persist the result.
    Dead-pid entries are pruned on every entry. fn mutates the dict in
    place and may return a value (the read primitives use this)."""
    lock = LEASES_FILE + ".lock"
    fd = os.open(lock, os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            with open(LEASES_FILE) as f:
                reg = json.load(f)
        except (OSError, ValueError):
            reg = {}
        reg = {b: e for b, e in reg.items()
               if _pid_alive(int((e or {}).get("pid", 0)))}
        out = fn(reg)
        tmp = LEASES_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(reg, f)
        os.replace(tmp, LEASES_FILE)
        return out
    finally:
        os.close(fd)


def leases():
    """The live registry (dead holders pruned) - the web-gui's mission
    status read."""
    return _leases_update(lambda reg: dict(reg))


# Mission order -> expected evidence (the doctrine: the bot's reply and
# position are the only truth, never the order alone). Every mission leg
# asserts its evidence before reporting success; bare strategy whispers
# (nc/rpg status) remain fire-and-forget and are documented as such.
def _lease_kind(bot):
    e = _leases_update(lambda reg: reg.get(bot))
    return e["kind"] if e else None


_LEASE_VERBS = {"farm": "farming in", "travel": "travelling to",
                "walk": "marching to", "vendor": "selling in"}

def _lease_busy(bot):
    """The refusal message naming what the bot is actually doing, or None."""
    e = _leases_update(lambda reg: reg.get(bot))
    if not e:
        return None
    return "%s is already %s %s" % (bot, _LEASE_VERBS[e["kind"]], e["name"])


def _take_lease(bot, kind, name):
    """One mission per bot: refuse if any lease is held."""
    def take(reg):
        if bot in reg:
            return reg[bot]              # lost the race: report the winner
        reg[bot] = {"kind": kind, "name": name, "pid": os.getpid(),
                    "ts": time.time()}
        return None
    clash = _leases_update(take)
    if clash:
        return "%s is already %s %s" % (bot, _LEASE_VERBS[clash["kind"]],
                                        clash["name"])
    return None


def _release_lease(bot):
    _leases_update(lambda reg: reg.pop(bot, None))


MISSION_EVIDENCE = {
    "travel": "live position within 500yd of the game_tele point, right map",
    "farm":   "same as travel, then the keeper's re-arm sends (3 failures stop) "
              "and the drift watchdog re-verifies the position every cycle",
    "walk":   "live position progressing toward the target on every tick",
    "vendor": "same as travel; the sell whisper itself is fire-and-forget "
              "(no read-back proof exists for sells yet - the bags flag "
              "clears when the character save flushes)",
}


def _next_hop(px, py, tx, ty):
    """Next order toward the target. Within PATH_DIRECT yards the target is
    ordered DIRECTLY (one pathfinder search routes it around ramps/canals);
    beyond that, a straight-line hop capped at WALK_HOP. Returns
    (hx, hy, remaining_distance)."""
    dx, dy = tx - px, ty - py
    dist = (dx * dx + dy * dy) ** 0.5
    if dist <= PATH_DIRECT:
        return tx, ty, dist
    return (px + dx / dist * WALK_HOP, py + dy / dist * WALK_HOP, dist)


def _walk_mission(bot, tx, ty, tmap, name, master, restore=None):
    """March one bot to (tx, ty) on map tmap. Runs in its own thread and
    reports to the master through the normal whisper path."""
    try:
        for c in ("nc -new rpg,-grind,-gather,-follow",):
            try:
                send_order(bot, c)
            except Exception:
                pass
            time.sleep(1)
        t0 = time.time()
        stalled = 0
        while time.time() - t0 < WALK_MAX:
            pos = _live_position(bot)
            if not pos:
                stalled += 1
                if stalled >= 2 * WALK_STALL:
                    say(master, "%s went silent on the march to %s - I stopped "
                                "the march; whisper me to retry." % (bot, name))
                    return
                time.sleep(WALK_TICK)
                continue
            if pos[3] != tmap:
                say(master, "%s is on map %d - %s is on map %d; that needs a "
                            "boat or zeppelin, not a march." % (bot, pos[3], name, tmap))
                return
            hx, hy, dist = _next_hop(pos[0], pos[1], tx, ty)
            if dist <= WALK_ARRIVE:
                for c in (restore or ("nc -new rpg,-grind,-quest,-gather,-follow",)):
                    try:
                        send_order(bot, c)
                    except Exception as e:
                        print("daemon: walk restore failed for %s: %s" % (bot, e))
                say(master, "%s has arrived at %s." % (bot, name))
                print("daemon: walk %s -> %s: arrived (%.0fs)" % (bot, name, time.time() - t0))
                return
            try:
                send_order(bot, "go %.1f;%.1f" % (hx, hy))
            except Exception as e:
                print("daemon: walk hop send failed for %s: %s" % (bot, e))
            time.sleep(WALK_TICK)
            new = _live_position(bot)
            if new and abs(new[0] - pos[0]) + abs(new[1] - pos[1]) > 5:
                stalled = 0
            else:
                stalled += 1
                if stalled >= WALK_STALL:
                    say(master, "%s got stuck on the way to %s - I stopped the "
                                "march at %s. The ground there may be "
                                "unpathable." % (bot, name, pos[4] or pos[:2]))
                    return
        say(master, "%s did not reach %s within %.0f minutes - march timed "
                    "out. I left them standing; whisper me to retry." % (bot, name, WALK_MAX / 60))
    except Exception as e:
        try:
            say(master, "the march of %s to %s failed: %s" % (bot, name, e))
        except Exception:
            pass
    finally:
        _release_lease(bot)


def _sidestep_probe(bot, pos, tx, ty):
    """Cone sampling on a stalled leg (the rpg engine's MoveFarTo trick):
    try hops rotated +-30/60/90 degrees off the direct line and keep the first
    one the bot actually walks (position moves > 5yd). Returns the new position
    or None if every angle is blocked too."""
    import math
    base = math.atan2(ty - pos[1], tx - pos[0])
    for delta in (0.52, -0.52, 1.05, -1.05, 1.57, -1.57):   # ~30/60/90 deg
        a = base + delta
        hx = pos[0] + math.cos(a) * WALK_HOP
        hy = pos[1] + math.sin(a) * WALK_HOP
        try:
            send_order(bot, "go %.1f;%.1f" % (hx, hy))
        except Exception:
            continue
        time.sleep(WALK_TICK)
        new = _live_position(bot)
        if new and abs(new[0] - pos[0]) + abs(new[1] - pos[1]) > 5:
            return new
    return None



def _stand_down(bot):
    """Mission prologue: strip the engine's own agendas (follow-cling,
    grind/gather/rpg wander) so the bot obeys the mission alone."""
    for c in ("nc -new rpg,-grind,-gather,-follow",):
        try:
            send_order(bot, c)
        except Exception:
            pass
        time.sleep(1)


def _teleport_leg(bot, tx, ty, tmap, name, master, timeout=30):
    """The shared tele leg: narrate, '.tele name', then CONFIRM from a live
    position read (within 500yd of the game_tele point on the right map) -
    the MISSION_EVIDENCE['travel'/'farm'] assertion. Returns True/False;
    never trusts the order alone."""
    t0 = time.time()
    say(master, "%s is travelling to %s." % (bot, name))
    # A teleported bot with +follow runs straight back to its master
    # (live 2026-12-02: 'bots running back to leo when teleported'). The
    # 2026-12-01 no-touch rule stands for everything else - disarm ONLY
    # follow around the teleport.
    try:
        send_order(bot, "nc -follow")
    except Exception:
        pass
    send_order(bot, "travel %s" % name)
    while time.time() - t0 < timeout:
        time.sleep(3)
        pos = _live_position(bot)
        if pos and pos[3] == tmap and \
                (pos[0] - tx) ** 2 + (pos[1] - ty) ** 2 < 500.0 ** 2:
            return True
    return False


def _restore(bot, restore=None):
    """Mission epilogue: hand the bot back its NEUTRAL life (everything
    off). The OLD default re-armed the wander engine + grind the moment
    a travel ended - live 2026-11-24: a summoned bot ran off the instant
    its teleport completed. Operators set their own state with the pills;
    the mission leaves the bot where it was put (idle)."""
    for c in (restore or ("nc -new rpg,-grind,-quest,-gather,-follow",)):
        try:
            send_order(bot, c)
        except Exception as e:
            print("daemon: restore failed for %s: %s" % (bot, e))


def _travel_mission(bot, tx, ty, tmap, name, master, restore=None):
    """Teleport travel (owner decision 2026-11-11): Leo (gmlevel 3) moves the
    bot with '.tele name <bot> <location>'. The stock 'taxi ?'/'taxi <n>'
    commands are a SILENT NO-OP for Leo-mastered bots - TaxiAction returns
    from the HasGameClientMaster() follower branch before the list/number
    handling, and Leo's headless client is a real player session (source-
    pinned TaxiAction.cpp/PlayerbotAI.cpp @ 405f8119; live 2026-11-11: 'no
    taxi from FM' at Dungar AND Thor, then a manual 'taxi ?' at 15yd from
    Dungar returned nothing at all). The mission stands the bot down,
    teleports it to the game_tele point, confirms the arrival from a live
    position read, restores it, and reports."""
    try:
        # NO state changes around a teleport (operator 2026-12-01):
        # the bot keeps whatever strategy state it had - travel only
        # moves it. No _stand_down, no _restore.
        t0 = time.time()
        arrived = _teleport_leg(bot, tx, ty, tmap, name, master)
        if arrived:
            say(master, "%s has arrived at %s." % (bot, name))
            print("daemon: travel %s -> %s: arrived (%.0fs)"
                  % (bot, name, time.time() - t0))
        else:
            say(master, "%s did not arrive at %s - the move did not land; "
                        "whisper me to retry." % (bot, name))
    except Exception as e:
        try:
            say(master, "the journey of %s to %s failed: %s" % (bot, name, e))
        except Exception:
            pass
    finally:
        _release_lease(bot)


def _watch_reply(bot, wait=5):
    """Return the next reply FROM this bot (its text), or None. Content
    scanned from the event stream - NOT correlation matched: the tunnel
    binds a bot's whisper reply to the OLDEST pending whisper to that
    bot, so arms sent within the 30s reply window steal the binding
    (live: sell answers and status answers bound to strategy arms and
    the real ask always timed out). The tunnel records the reply event
    regardless of binding - watch for THAT."""
    try:
        evs = tunnel("get_recent_events", limit=1)["events"]
        newest = int(evs[0]["id"]) if evs else 0
    except Exception:
        newest = 0
    for _ in range(wait):
        time.sleep(2)
        try:
            evs = tunnel("get_events_since",
                         after_id=newest, limit=50)["events"]
        except Exception:
            continue
        for x in evs:
            if x.get("direction") == "reply" and \
                    str(x.get("sender") or "").lower() == bot.lower():
                return str(x.get("command") or "")
    return None


def _bot_ask(bot, question, want, wait=None):
    """Mission-internal readback (see _watch_reply for why the answer is
    content-matched): ask, wait for the bot's reply, check its text."""
    try:
        evs = tunnel("get_recent_events", limit=1)["events"]
        newest = int(evs[0]["id"]) if evs else 0
    except Exception:
        newest = 0
    try:
        send_order(bot, question)
    except Exception as e:
        print("director: ask_bot send failed for %s (%r): %s"
              % (bot, question, e), flush=True)
        return None
    txt = _watch_reply(bot, wait or 5)
    if txt is None:
        return None
    return want.lower() in txt.lower()
    """Mission-internal readback: send a query whisper (e.g. 'rpg status'),
    then watch the event stream for the bot's REPLY and check its content.
    The readback is the difference between commanding a bot and KNOWING
    what it is doing (operator 2026-11-23: 'are you pinging rpg status to
    see if they are doing what they are told?').
    Content-matched, not correlation-matched: the tunnel binds a bot's
    whisper reply to the OLDEST pending whisper to that bot - arms sent
    within the 30s reply window steal the binding (live: the status
    answer bound to the strategy arm and the ask always timed out). The
    tunnel records the reply event regardless of binding, so watching for
    a reply FROM this bot after the ask is older-proof."""
    try:
        evs = tunnel("get_recent_events", limit=1)["events"]
        newest = int(evs[0]["id"]) if evs else 0
    except Exception:
        newest = 0
    try:
        send_order(bot, question)
    except Exception:
        return None
    for _ in range(wait or 5):
        time.sleep(2)
        try:
            evs = tunnel("get_events_since",
                         after_id=newest, limit=50)["events"]
        except Exception:
            continue
        for x in evs:
            if x.get("direction") == "reply" and \
                    str(x.get("sender") or "").lower() == bot.lower():
                return want.lower() in str(x.get("command") or "").lower()
    return None


def ask_bot(bot, question, wait=5, nowait=False):
    """Public readback seam (the web-gui 'status' op): send a query whisper
    and return the bot's reply text, or None if it never answers. See
    _watch_reply for why the answer is content-matched. Mission-internal:
    bypasses validate() by design - it is a READ, never a command (the
    'rpg status is read-only' doctrine forbids SENDING it as an order;
    reading via it is exactly its purpose per the owner note).
    nowait=True (the GUI passes it): a bot with a live pending answers
    instantly as no-answer instead of queueing the ask behind it."""
    if not re.fullmatch(r"[A-Za-z]+", str(bot or "")):
        return None
    try:
        send_order(bot, question, nowait=nowait)
    except Exception:
        return None
    return _watch_reply(bot, wait)


def ask_all_bots(names, question, wait=8, nowait=False):
    """The fleet readback (the web-gui status sweep): send the question to
    every name (paced - the FIFO serializes writes at PACE and the per-bot
    queue serializes same-bot sends, so the inter-send gap is small), then
    collect each bot's reply from the event stream. Returns
    {name: reply or None}. nowait=True (the GUI passes it): busy bots are
    skipped instantly instead of queueing QUEUE_TIMEOUT each."""
    try:
        evs = tunnel("get_recent_events", limit=1)["events"]
        newest = int(evs[0]["id"]) if evs else 0
    except Exception:
        newest = 0
    todo = set(names)
    for n in sorted(todo):
        try:
            send_order(n, question, nowait=nowait)
        except Exception as e:
            print("director: ask_all_bots send failed for %s: %s"
                  % (n, e), flush=True)
            todo.discard(n)
        time.sleep(0.3)   # the FIFO paces at ~7/s; the per-bot queue
                          # handles same-bot serialization
    answers = {n: None for n in names}
    for _ in range(wait):
        time.sleep(2)
        try:
            evs = tunnel("get_events_since",
                         after_id=newest, limit=200)["events"]
        except Exception:
            continue
        for x in evs:
            if x.get("direction") != "reply":
                continue
            who = str(x.get("sender") or "")
            if who in todo:
                answers[who] = str(x.get("command") or "")
                todo.discard(who)
        if not todo:
            break
    return answers


def _farmzone_mission(bot, tx, ty, tmap, name, master):
    """The operator's gather sequence (2026-11-25), verbatim: the skill
    gate has already passed in the web-gui. 1) LEO travels to the zone
    first (only Leo can teleport, and summon anchors the bot AT the
    master - the geometry of the one confirmed-good live run). 2) summon
    the bot. 3) VERIFY the landing (position probe; never arm a gather
    on an unverified position). 4) kick it from the group (raid XP +
    'AI was reset to defaults' clears locked states on purpose).
    5) the live-proven arm pair, 5s apart. 6) keeper: drift watchdog +
    activity monitor (summon-back instead of GM tele)."""
    try:
        _stand_down(bot)
        try:
            send_order(master, "travel %s" % name)
        except Exception as e:
            print("director: farmzone Leo-travel failed: %s" % e)
        time.sleep(4)
        try:
            send_order(bot, "summon")
        except Exception as e:
            say(master, "%s could not be summoned to %s (%s) - ending the "
                        "farm." % (bot, name, e))
            _release_lease(bot)
            return
        ok_at = None
        for _ in range(3):
            pos = _live_position(bot)
            if pos is not None and pos[3] == tmap and \
                    (pos[0] - tx) ** 2 + (pos[1] - ty) ** 2 < 800.0 ** 2:
                ok_at = pos
                break
            time.sleep(3)
        if ok_at is None:
            say(master, "%s did not arrive at %s after the summon - I am "
                        "not arming a gather on an unverified position; "
                        "whisper me to retry." % (bot, name))
            _release_lease(bot)
            return
        try:
            send_order(bot, "leave")
        except Exception as e:
            print("director: farmzone leave failed for %s: %s" % (bot, e))
        time.sleep(3)
        for c in ("nc +new rpg,-follow", "rpg do gather"):
            try:
                send_order(bot, c)
            except Exception as e:
                print("director: farmzone arm failed for %s: %s" % (bot, e))
            time.sleep(5)
        gathering = _bot_ask(bot, "rpg status", "gather")
        say(master, "%s has been summoned to %s and %s."
            % (bot, name,
               "is gathering" if gathering
               else "did not confirm gathering - run 'who' and check the "
                    "skill table; do not trust this run"))
        print("daemon: farmzone %s -> %s: %s (keeper every %ds)"
              % (bot, name,
                 "gathering" if gathering else "UNCONFIRMED", FARM_REFRESH))
        misses = 0
        while _lease_kind(bot) == "farm":
            time.sleep(FARM_REFRESH)
            pos = _live_position(bot)
            if pos is None:
                misses += 1
                if misses >= 3:
                    say(master, "%s stopped answering in %s - I stopped the "
                                "farming; whisper me to retry." % (bot, name))
                    break
                continue
            if pos[3] != tmap or \
                    (pos[0] - tx) ** 2 + (pos[1] - ty) ** 2 >= 800.0 ** 2:
                say(master, "%s has drifted away from %s - summoning them "
                            "back to me." % (bot, name))
                try:
                    send_order(bot, "summon")
                except Exception:
                    pass
                time.sleep(4)
            act = _bot_ask(bot, "rpg status", "gather")
            if act is None:
                misses += 1
                if misses >= 3:
                    say(master, "%s stopped answering in %s - I stopped the "
                                "farming; whisper me to retry." % (bot, name))
                    break
                continue
            if act is False:
                say(master, "%s is not gathering in %s anymore - kicking "
                            "'rpg do gather' again." % (bot, name))
                try:
                    send_order(bot, "rpg do gather")
                except Exception:
                    pass
            try:
                send_order(bot, "nc +new rpg,-follow")
                misses = 0
            except Exception:
                misses += 1
        _release_lease(bot)
    except Exception as e:
        print("director: farmzone mission crashed for %s: %s" % (bot, e))
        _release_lease(bot)


def _farm_mission(bot, tx, ty, tmap, name, master):
    """Gather-keeper (live 2026-11-11: 'sent golbez to stv, told her to gather,
    now shes back in EPL'): 'rpg status do gather' lasts exactly 15 minutes
    (statusDoGatherDuration, NewRpgAction.h @ 405f8119), then the rpg engine
    goes IDLE and RandomChangeStatus can fly the bot to a random
    level-appropriate destination (RPG_TRAVEL_FLIGHT, weight 15 - a lvl 60
    bot's optimal list is EPL-era zones). The keeper stands the bot down,
    teleports it to the zone, arms the GATHER STRATEGY (nc - owner 2026-11-12:
    'rpg status' is READ-ONLY on this build; commands go through nc only),
    and re-asserts the strategy line every FARM_REFRESH seconds so the bot
    stays put. A stand-down order (nc -new rpg...) cancels the keeper via
    validate()."""
    try:
        _stand_down(bot)
        t0 = time.time()
        if not _teleport_leg(bot, tx, ty, tmap, name, master):
            say(master, "%s did not arrive at %s - the move did not land; "
                        "whisper me to retry." % (bot, name))
            return
        # operator steps 2026-11-23 (the mod-playerbots wiki workflow):
        #   1. strategies: 'nc +new rpg,-follow' (ENGINE ON - a bare
        #      '+gather' with the engine off makes bots stand still, live:
        #      the whole fleet idled; grind/quest off so gather is the
        #      only enabled strategy)
        #   2. the ACTION LAUNCHER: 'rpg do gather' - strategies alone do
        #      not start anything
        #   3. verify with the 'rpg status' readback (expect do_gather)
        # Caveat the operator documented: node usability is gated by the
        # bot's mining/herbalism SKILL (and a mining pick for miners), not
        # level - farm bots need the professions to actually gather.
        for c in ("nc +new rpg,-follow",
                  "rpg do gather"):
            try:
                send_order(bot, c)
            except Exception as e:
                print("daemon: farm arm failed for %s: %s" % (bot, e))
            # operator 2026-11-24: commands to the same bot need SECONDS
            # between them - 1s was too fast and the launcher was dropped
            # by the client before the strategy reloaded (live: gather
            # never started)
            time.sleep(5)
        gathering = _bot_ask(bot, "rpg status", "gather")
        say(master, "%s has arrived at %s and %s."
            % (bot, name,
               "is gathering" if gathering
               else "did not confirm gathering - watch the rpg "
                    "status; the bot may lack the profession skill"))
        print("daemon: farm %s -> %s: gathering (keeper re-arms every %ds)"
              % (bot, name, FARM_REFRESH))
        misses = 0
        while _lease_kind(bot) == "farm":
            time.sleep(FARM_REFRESH)
            if _lease_kind(bot) != "farm":
                break
            if FARM_MAX and time.time() - t0 > FARM_MAX:
                try:
                    send_order(bot, "nc -new rpg,-gather,-follow")
                except Exception:
                    pass
                say(master, "%s has farmed %s long enough - standing them "
                            "down; whisper 'farm %s' to send them back."
                            % (bot, name, name))
                break
            # THE DRIFT WATCHDOG: an armed strategy is NOT proof the bot
            # stayed - the rpg engine can fly it anywhere at any moment
            # (live 2026-11-23: a bot leased 'farming in Westfall' was
            # found standing in Stormwind doing nothing, and nothing ever
            # checked). Each keep-alive cycle verifies the bot is still AT
            # the spot it was sent to - same evidence predicate as the
            # arrival check - and sends it back if it drifted.
            pos = _live_position(bot)
            if pos is None:
                misses += 1
                if misses >= 3:
                    say(master, "%s stopped answering in %s - I stopped the "
                                "farming; whisper me to retry."
                                % (bot, name))
                    break
                continue
            if pos[3] != tmap or \
                    (pos[0] - tx) ** 2 + (pos[1] - ty) ** 2 >= 500.0 ** 2:
                say(master, "%s has drifted away from %s - sending them "
                            "back." % (bot, name))
                if not _teleport_leg(bot, tx, ty, tmap, name, master):
                    say(master, "%s did not come back to %s - ending their "
                                "farm." % (bot, name))
                    break
            # THE ACTIVITY MONITOR (operator 2026-11-23: 'are you pinging
            # rpg status to see if they are doing what they are told?'):
            # read back what the bot is DOING each cycle - if the status
            # is not gather, kick the action launcher again (strategies
            # alone do not keep a bot gathering).
            act = _bot_ask(bot, "rpg status", "gather")
            if act is None:
                misses += 1
                if misses >= 3:
                    say(master, "%s stopped answering in %s - I stopped the "
                                "farming; whisper me to retry."
                                % (bot, name))
                    break
                continue
            if act is False:
                say(master, "%s is not gathering in %s anymore - kicking "
                            "'rpg do gather' again." % (bot, name))
                try:
                    send_order(bot, "rpg do gather")
                except Exception:
                    pass
            try:
                send_order(bot, "nc +new rpg,-follow")
                misses = 0
            except Exception:
                misses += 1
                if misses >= 3:
                    say(master, "%s stopped answering in %s - I stopped the "
                                "farming; whisper me to retry." % (bot, name))
                    break
    except Exception as e:
        try:
            say(master, "the farming of %s in %s failed: %s" % (bot, name, e))
        except Exception:
            pass
    finally:
        _release_lease(bot)


def _vendor_mission(bot, tx, ty, tmap, name, master):
    """Vendor run (web-gui op, the full-bags flag's action): stand the bot
    down, teleport it to the town (arrival evidence-checked exactly like
    travel), then whisper 's vendor'. The sell itself is fire-and-forget -
    the same doctrine as strategy whispers: no read-back proof exists for
    sells on this build yet, and the bags flag clears when the character
    save flushes (minutes)."""
    try:
        _stand_down(bot)
        t0 = time.time()
        if not _teleport_leg(bot, tx, ty, tmap, name, master):
            say(master, "%s did not arrive at %s - the vendor run did not "
                        "land; whisper me to retry." % (bot, name))
            return
        sold = None
        try:
            send_order(bot, "s vendor")
            # the sell is no longer fire-and-forget: watch the stream for
            # the bot's answer (content-matched - see _watch_reply; the
            # tunnel's oldest-pending binding makes correlation asking
            # miss answers stolen by the mission's own stand-down arm)
            sold = _watch_reply(bot, 5)
        except Exception as e:
            print("daemon: vendor sell failed for %s: %s" % (bot, e))
        if sold:
            say(master, "%s sold at %s - the vendor answered: %s"
                % (bot, name, sold[:140]))
            print("daemon: vendor %s -> %s: sold (%.0fs)"
                  % (bot, name, time.time() - t0))
        else:
            say(master, "%s did NOT sell at %s - no answer to the sell "
                        "command; the spot may have no vendor in range. "
                        "Whisper the bot directly to check." % (bot, name))
            print("daemon: vendor %s -> %s: NO SELL EVIDENCE (%.0fs)"
                  % (bot, name, time.time() - t0))
    except Exception as e:
        try:
            say(master, "the vendor run of %s to %s failed: %s" % (bot, name, e))
        except Exception:
            pass
    finally:
        _release_lease(bot)


def _start_walk(o, master):
    """Launch (or refuse) the mission for a validated walk/travel/farm order.
    'travel' is the teleport mission; 'walk' is the ground march; 'farm' is
    the teleport + gather-keeper."""
    (tx, ty, tmap), name = o["_walk"]
    kind = ("farm" if o.get("_farm") else
            "vendor" if o.get("_vendor") else
            "travel" if o.get("_travel") else "walk")
    err = _take_lease(o["bot"], kind, name)
    if err:
        return err
    if o.get("_farmzone"):
        threading.Thread(target=_farmzone_mission,
                         args=(o["bot"], tx, ty, tmap, name, master),
                         daemon=True).start()
        return None
    if kind == "farm":
        threading.Thread(target=_farm_mission,
                         args=(o["bot"], tx, ty, tmap, name, master),
                         daemon=True).start()
        return None
    if kind == "vendor":
        threading.Thread(target=_vendor_mission,
                         args=(o["bot"], tx, ty, tmap, name, master),
                         daemon=True).start()
        return None
    mission = _travel_mission if o.get("_travel") else _walk_mission
    threading.Thread(target=mission,
                     args=(o["bot"], tx, ty, tmap, name, master), daemon=True).start()
    return None


def _tele_coords(name):
    """Coordinates of a game_tele location via db-search (exact name match,
    space-insensitive - live game_tele names are concatenated: "BootyBay"),
    or None. The only legal '.tele name' destinations come from that table."""
    try:
        rows = dbsearch("get_game_tele", name=name)["rows"]
    except Exception:
        return None
    want = name.lower().replace(" ", "")
    for r in rows:
        if r[0].lower().replace(" ", "") == want:
            return (float(r[2]), float(r[3]), int(r[1]))   # x, y, map
    return None


def _resolve_dest(dest):
    """Master-speak -> a legal game_tele name, or None (live 2026-11-12:
    'Have Crono level in Duskwoods' SKIPped - the model passed the colloquial
    plural through and the exact lookup found nothing). Chain, validation-side
    so a raw master phrasing lands even when the model does not translate:
    acronyms -> exact -> zone-table (zone name -> its hub town) -> singularize
    the trailing s -> fuzzy candidates (shortest containing match)."""
    d = ZONE_ABBREVIATIONS.get(dest.lower().strip(), dest.strip())
    if _tele_coords(d):
        return d
    z = d.lower().replace(" ", "")
    for zone, (hub, bracket) in ZONE_DESTINATIONS.items():
        if zone.lower().replace(" ", "") == z and _tele_coords(hub):
            return hub
    if d.lower().endswith("s") and _tele_coords(d[:-1]):
        return d[:-1]
    try:
        rows = dbsearch("get_game_tele", name=d)["rows"]
    except Exception:
        return None
    key = d.lower().replace(" ", "")
    best = None
    for r in rows:
        n = str(r[0])
        if key in n.lower().replace(" ", ""):
            if best is None or len(n) < len(best):
                best = n
    return best


def _bot_faction(bot):
    """Faction of a toon from its race (db-search get_character), or None."""
    try:
        row = _char_row(bot)
        return RACE_FACTION.get(int(row[3])) if row else None
    except Exception:
        return None


def cast_jobs(bot):
    """Profession codes of a toon from its DB skills (db-search get_skills)."""
    jobs = []
    for r in dbsearch("get_skills", toon=bot)["rows"]:
        code = SKILLS.get(int(r[0]))
        if code:
            jobs.append(code)
    return jobs


def cast_list(name, jobs):
    """Exact spell names Leo may tell this toon to cast (overrides + by job)."""
    spells = list(CAST_OVERRIDES.get(name, ()))
    for j in (jobs or []):
        spells.extend(CAST_SPELLS.get(j, ()))
    return spells


def roster_text(bots):
    if not bots:
        return "NONE on the bot accounts"
    parts = []
    for n, b in bots.items():
        parts.append("%s(acc %s, lvl %s, %s) %s"
                     % (n, b["account"].lower(), b["level"],
                        MAP_NAMES.get(b["map"], "map %s" % b["map"]),
                        "ONLINE" if b["online"] else "OFFLINE"))
    return "; ".join(parts)


def llm(messages):
    """One Ollama chat call. Output carries a runaway brake (num_predict):
    live 2026-11-10 one turn spiralled to 16,938 generated tokens at 144 t/s
    and ate the whole 120s timeout, while a healthy trace is ~940 tokens.
    Thinking stays ON by default (DIRECTOR_THINKING=0 opts out via
    "think": false); if the server rejects the field, retry once without it."""
    # keep_alive keeps the model resident on the GPU between whispers -
    # default Ollama unloads after 5m idle, and the reload is most of the
    # 20s first-reply latency. DIRECTOR_KEEP_ALIVE=-1 = never unload.
    _ka = os.environ.get("DIRECTOR_KEEP_ALIVE", "60m")
    try:
        keep_alive = int(_ka)          # "-1"/"3600" -> JSON number (Ollama: negative = forever)
    except ValueError:
        keep_alive = _ka               # "60m"/"24h" -> duration string
    opts = {"temperature": TEMPERATURE, "repeat_penalty": REPEAT_PENALTY,
            "top_k": TOP_K, "top_p": TOP_P}
    if MAX_TOKENS > 0:
        opts["num_predict"] = MAX_TOKENS
    body = {"model": MODEL, "messages": messages, "stream": False,
            "options": opts, "keep_alive": keep_alive}
    if not THINKING:
        body["think"] = False
    try:
        return _ollama_chat(body)
    except urllib.error.HTTPError as e:
        detail = b""
        try:
            detail = e.read()
        except Exception:
            pass
        if "think" in body and b"think" in detail.lower():
            print("daemon: ollama rejected the think flag (%s) - retrying without it"
                  % detail[:120])
            del body["think"]
            return _ollama_chat(body)
        raise


def _ollama_chat(body):
    req = urllib.request.Request(OLLAMA + "/api/chat",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as r:
        resp = json.loads(r.read())
    m = resp["message"]
    if DEBUG:
        th = (m.get("thinking") or "").strip()
        if th:
            print("daemon: thinking: %s" % th[:600].replace("\n", " "))
    content = (m.get("content") or "").strip()
    if content:
        return content
    # thinking models sometimes put the whole answer in the thinking channel
    # and emit no content (live 2026-11-10: empty content, done_reason=stop,
    # while the CoT held the planned JSON). Recover the fenced JSON instead of
    # reporting an empty reply to the master.
    th = m.get("thinking") or ""
    fence = _extract_json(th)
    if fence:
        print("daemon: empty content but the thinking held the answer - "
              "extracting the fenced JSON")
        return fence
    if resp.get("done_reason") == "length":
        print("daemon: llm hit the %s-token brake mid-generation "
              "(done_reason=length) - a spiral, capped" % MAX_TOKENS)
        # the TAIL of the thinking shows what the model was stuck repeating -
        # the tuning instrument for spiral diagnosis (owner 2026-11-11:
        # "tuning the LLM thinking is the most important thing")
        if th:
            print("daemon: spiral tail: %s" % th[-600:].replace("\n", " "))
    return ""


def llm_retry(messages, notify=None):
    """llm() with a single retry on empty output - some models occasionally
    return '' (seen live 2026-11-05); an empty reply must not look like silence.
    `notify` (daemon whisper turns only) fires once if the whole turn exceeds
    STILL_WORKING seconds, so a slow model is never mistaken for a hang."""
    done = threading.Event()
    if notify and STILL_WORKING > 0:
        def _nudge():
            if not done.wait(STILL_WORKING):
                try:
                    notify()
                except Exception as e:
                    print("daemon: still-working nudge failed: %s" % e)
        threading.Thread(target=_nudge, daemon=True).start()
    try:
        reply = llm(messages)
        if not reply.strip():
            print("daemon: empty LLM reply from %s - retrying once" % MODEL)
            messages.append({"role": "user",
                             "content": "Output ONLY the JSON object now. Nothing else."})
            reply = llm(messages)
            messages.pop()
        return reply
    finally:
        done.set()


class _StampedStdout:
    """daemon.log lines carry no timestamps of their own - stamp every
    non-empty write so a hung or slow turn is visible in the log timeline
    (live 2026-11-10: grep for a wall-clock window matched nothing)."""

    def __init__(self, out):
        self._out = out

    def write(self, s):
        if s.strip():
            s = time.strftime("%Y-%m-%d %H:%M:%S ") + s
        return self._out.write(s)

    def flush(self):
        self._out.flush()


def _extract_json(text, fences=True):
    """First JSON object in text: a fenced ```json block wins (the model has
    live-emitteed triple-DOUBLE-QUOTE fences too - 2026-11-11 'gather only in
    stv' - so both fence spellings count); otherwise the first balanced {...}
    (string-aware, so braces inside strings don't count).
    Returns the raw candidate string, or None."""
    if fences:
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S | re.I)
        if not m:
            m = re.search(r'"""(?:json)?\s*(\{.*?\})\s*"""', text, re.S | re.I)
        if m:
            return m.group(1)
    start = text.find("{")
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


TICK, DQ, SQ = "`", chr(34), "'"


def _loads(cand):
    """Lenient json.loads for model output: real control characters inside
    string values (newlines the model did not escape) fail strict parsing -
    strict=False accepts them (live 2026-11-12: a leaked fenced fragment made
    the outer contract unparseable in strict mode and the whole turn fell back
    to plain text)."""
    try:
        return json.loads(cand)
    except json.JSONDecodeError:
        return json.loads(cand, strict=False)


def _reply_salvage(text):
    """When the fallback text is a contract-shaped wrapper (the model leaked a
    quoted fragment inside its reply value, making the contract unparseable),
    salvage the prose from the reply value instead of whispering the wrapper."""
    m = re.search(DQ + "reply" + DQ + r"\s*:\s*" + DQ + r"([^" + DQ + r"]*)", text)
    return m.group(1) if m else text


def _reply_hygiene(reply):
    """Strip contract fragments the model leaked into its reply prose (live
    2026-11-12: 'Ayla and Mog are moving to Ashenvale.' followed by a
    mis-fenced {"query": ...} block - the master saw the raw JSON flattened
    into the whisper). Keep the prose, drop the fragment."""
    if not isinstance(reply, str):
        return "I got tangled mid-thought - say that again and I'll retry."
    m = re.search(TICK + "{2,}|" + DQ + "{3}|" + SQ + "{2,}(json)?"
                  + "|" + re.escape("{") + r"\s*" + DQ
                  + "(query|reply|orders)", reply)
    if m:
        print("parse_orders: reply carried contract JSON - stripping it "
              "(prose kept)")
        reply = reply[:m.start()].rstrip(" ,;\t\n")
        if not reply:
            reply = "I got tangled mid-thought - say that again and I'll retry."
    return reply


def parse_orders(text):
    r"""THE LLM-output boundary: raw model text -> a shape-validated contract
    {reply, orders, queries}. Every path a model can be wrong lands here:
    fences in either spelling, empty content, capped/truncated contracts,
    wrong-typed fields, malformed order and query entries, and leaked
    fragments of the contract itself inside the reply prose. Nothing the
    model produced reaches validate(), run_queries() or the tunnel except
    through this shape check. (The old greedy r"\{.*\}" match silently
    dropped ALL orders when the model fenced the JSON and added prose with
    braces afterwards; balanced extraction fixes that.)"""
    cand = _extract_json(text)
    if not cand:
        if re.search(r"```|\"\"\"|^\s*\{", text):
            # a fence/brace with NO balanced object inside = the generation
            # was capped mid-contract (live 2026-11-11: '"\"\"json\n{"query":
            # "recipes", "text": "ha"' - done_reason=length cut the query
            # string in half). Whispering the truncation would only produce
            # a tunnel refusal at the reply stage.
            print("parse_orders: reply holds an unbalanced JSON contract "
                  "(%d chars) - capped mid-generation, answering with a retry "
                  "note instead" % len(text))
            return {"reply": "I got tangled mid-thought - say that again and "
                            "I'll retry.", "orders": [], "queries": []}
        return {"reply": _reply_hygiene(text), "orders": [], "queries": []}
    try:
        obj = _loads(cand)
    except json.JSONDecodeError:
        print("parse_orders: extracted block is not valid JSON (%d chars); "
              "treating the whole reply as plain text, orders=[]" % len(cand))
        return {"reply": _reply_hygiene(_reply_salvage(text)), "orders": [],
                "queries": []}
    if not isinstance(obj, dict):
        print("parse_orders: contract is a %s, not an object - "
              "treating the reply as plain text" % type(obj).__name__)
        return {"reply": _reply_hygiene(text), "orders": [], "queries": []}
    if set(obj) - {"reply", "orders", "queries"}:
        # live 2026-11-12: the reply carried a fenced {"query": ...} block and
        # the fence regex stole IT as the contract, dropping the real one. An
        # object with keys outside the contract vocabulary is a leaked
        # fragment. First try the balanced scan (string-aware, so the fragment
        # inside the reply value does not break the outer object); if that
        # recovers a real contract use it, else fall back to plain text.
        cand2 = _extract_json(text, fences=False)
        try:
            obj2 = _loads(cand2) if cand2 else None
        except json.JSONDecodeError:
            obj2 = None
        if isinstance(obj2, dict) and not (set(obj2) - {"reply", "orders",
                                                       "queries"}):
            print("parse_orders: the fence regex stole a leaked fragment "
                  "(keys %s) - recovered the outer contract via the balanced "
                  "scan" % sorted(obj))
            obj = obj2
        else:
            print("parse_orders: extracted object is a leaked fragment "
                  "(keys %s), not the contract - treating the reply as plain "
                  "text" % sorted(obj))
            return {"reply": _reply_hygiene(_reply_salvage(text)), "orders": [],
                    "queries": []}
    reply = obj.get("reply", "")
    if not isinstance(reply, str):
        print("parse_orders: reply is a %s, not text - answering with a "
              "retry note instead" % type(reply).__name__)
    reply = _reply_hygiene(reply)
    orders = obj.get("orders", [])
    if not isinstance(orders, list):
        print("parse_orders: orders is a %s, not a list - dropping them all"
              % type(orders).__name__)
        orders = []
    clean_orders = []
    for o in orders:
        if isinstance(o, dict) and isinstance(o.get("bot"), str) \
                and isinstance(o.get("cmd"), str):
            clean_orders.append(o)
        else:
            print("parse_orders: dropped a malformed order entry: %.80r" % (o,))
    queries = obj.get("queries", [])
    if not isinstance(queries, list):
        print("parse_orders: queries is a %s, not a list - dropping them all"
              % type(queries).__name__)
        queries = []
    clean_queries = []
    for q in queries:
        if isinstance(q, dict) and isinstance(q.get("query"), str):
            clean_queries.append(q)
        else:
            print("parse_orders: dropped a malformed query entry: %.80r" % (q,))
    return {"reply": reply, "orders": clean_orders, "queries": clean_queries}


def is_master_cmd(cmd):
    return any(cmd == mc or cmd.startswith(mc + " ") for mc in MASTER_CMDS)


def is_group_cmd(cmd):
    return any(cmd == gc or cmd.startswith(gc + " ") for gc in GROUP_CMDS)


def order_line(bot, cmd):
    """Display/audit form of an order (the tunnel applies the same split when
    it actually sends: master cmds go to the server, others are /w to the bot)."""
    if is_master_cmd(cmd):
        return ".playerbots %s %s" % (cmd, bot)
    if is_group_cmd(cmd):
        return ".group remove %s" % bot
    low = cmd.strip().lower()
    if low == "boat" or low.startswith("boat "):
        return ".tele name %s %s" % (bot, cmd.strip()[4:].strip())
    if low == "carriage" or low.startswith("carriage "):
        return ".tele name %s %s" % (bot, cmd.strip()[8:].strip())
    if low == "travel" or low.startswith("travel "):
        return ".tele name %s %s" % (bot, cmd.strip()[6:].strip())
    if low == "farm" or low.startswith("farm "):
        return ".tele name %s %s" % (bot, cmd.strip()[4:].strip())
    return "/w %s %s" % (bot, cmd)


def validate(order, bots):
    bot = str(order.get("bot", ""))
    cmd = str(order.get("cmd", ""))
    low = cmd.strip().lower()
    if low == "group remove" or low.startswith("group remove "):
        # normalize {"bot": X, "cmd": "group remove Y"} -> target Y (or X)
        target = cmd.strip()[len("group remove"):].strip() or bot
        if not re.fullmatch(r"[A-Za-z]+", target):
            return "SKIP: bad group remove target %r" % target
        order["bot"] = target
        order["cmd"] = "group remove"
        bot, cmd, low = target, "group remove", "group remove"
    if bot.strip().lower() == "all":
        return "SKIP: broadcast order was not expanded (internal error)"
    if re.search(r"[\n`{}]", cmd) or len(cmd) > 120:
        # a cmd is ONE line, no fences/braces (live 2026-11-11: the model put
        # its narration - 'Requesting flight path to STV.\n"json...' - into the
        # cmd field; the tunnel refused the garbage, but the turn crashed at
        # the send instead of being skipped here with a clear reason)
        return ("SKIP %s: malformed command shape (not a bot command): %r"
                % (bot, cmd[:60]))
    if any(low == f or low.startswith(f + " ") for f in FORBIDDEN):
        return "SKIP %s: FORBIDDEN command (purity rails - always refused): %r" % (bot, cmd)
    if low == "go travel" or low.startswith("go travel "):
        return ("SKIP %s: 'go travel' is DEAD on this build (the travel catalogs "
                "never load - live 31/31 FAIL, A24); order "
                "'travel <destination>' instead - the system runs the journey"
                % bot)
    if low == "go" or low.startswith("go "):
        # ALL bare 'go' orders are MISSION-INTERNAL (the missions issue go
        # x;y legs themselves); from the LLM they are broken one-shots -
        # 'go x;y' silent-fails past the 3s path search (live 2026-11-10),
        # and 'go <name>' is a no-op GoAction cannot parse (live 2026-11-11:
        # 'go Booty Bay' was sent, Golbez never moved). The brain must use
        # the mission orders.
        return ("SKIP %s: bare 'go' orders are mission-internal; order "
                "'travel <destination>' (teleport), 'farm <destination>' "
                "(travel + keep gathering) or 'walk <destination>' "
                "(ground) instead" % bot)
    if bot.strip().lower() in HANDPLAY and not cmd.startswith("bot remove"):
        return ("SKIP %s: hand-play toon, never commanded or brought "
                "online as a bot (DIRECTOR_HANDPLAY)" % bot)
    if low == "group remove":
        # may only ever hit a CURRENT member of Leo's own group (live DB check
        # via db-search), never Leo himself. Bot members are rewritten to the
        # plain "leave" whisper (LeaveGroupAction - works with SEC_PLAYER, no
        # GM needed); human members go out as '.group remove <name>' from Leo's
        # session, which needs Leo's account to hold rbac_perm_command_group_remove
        # (Console::No command - no remote path can run it; see the
        # GROUP_CMDS note).
        if bot.lower() == LEO.lower():
            return "SKIP: cannot remove Leo from his own group"
        try:
            members = group_members(LEO)
        except Exception as e:
            return "SKIP group remove: group lookup failed: %s" % e
        if not members:
            return "SKIP group remove: %s is not in a group" % LEO
        if bot not in members:
            return "SKIP %s: not a member of %s's group (members: %s)" % (
                bot, LEO, ",".join(members))
        acct = (_sender_account(bot) or "").lower()
        bot_pfx = ACCOUNT_LIKE.lower().rstrip("%")
        if (acct.startswith(bot_pfx)
                and not acct.startswith(MASTER_ACCOUNT.lower().rstrip("%"))
                and not acct.startswith(SHELL_ACCOUNT.lower().rstrip("%"))):
            order["cmd"] = "leave"   # bot leaves by itself - no GM needed
            cmd, low = "leave", "leave"
        else:
            return None               # human member: '.group remove <name>' line
    if low == "boat" or low.startswith("boat "):
        dest = cmd.strip()[4:].strip()
        routes = [r for r in TRAVEL_ROUTES if r[1].lower() == dest.lower()]
        if not routes:
            return ("SKIP %s: %r is not an arrival harbor of any route (routes: %s)"
                    % (bot, dest, "; ".join("%s->%s" % (r[0], r[1]) for r in TRAVEL_ROUTES)))
        if bot not in bots:
            return "SKIP %s: not online (census)" % bot
        faction = _bot_faction(bot)
        usable = [r for r in routes if r[3] == "neutral" or r[3] == faction]
        if not usable:
            return ("SKIP %s: no %s route to %s (zeppelins are Horde infrastructure)"
                    % (bot, faction or "unknown-faction", dest))
        # the bot must actually be at a departure dock - live position check
        pos = _live_position(bot)
        if not pos:
            return ("SKIP boat %s: could not read a live position (bot offline, "
                    "AI-dead, or the tunnel timed out)" % bot)
        for r in usable:
            dock = _tele_coords(r[0])
            if dock and dock[2] == pos[3]:
                if (pos[0] - dock[0]) ** 2 + (pos[1] - dock[1]) ** 2 < BOAT_DOCK_RADIUS ** 2:
                    order["_route"] = (r[0], r[1], r[2])
                    # canonicalize the destination to the game_tele row's
                    # own spelling (live rows are concatenated: MenethilHarbor)
                    # so the '.tele name' line names a location the core knows
                    canon = _tele_canonical(r[1])
                    if canon:
                        order["cmd"] = "boat %s" % canon
                    return None
        return ("SKIP boat %s: not at a departure harbor (needs to be within %d yd "
                "of %s; live position says %s)"
                % (bot, BOAT_DOCK_RADIUS, "/".join(r[0] for r in usable), pos[4] or pos[:3]))
    if low == "carriage" or low.startswith("carriage "):
        dest = cmd.strip()[8:].strip()
        if not CARRIAGE:
            return ("SKIP %s: carriage is disabled (DIRECTOR_CARRIAGE=0 - legs to "
                    "the dock are walks)" % bot)
        if dest.lower() not in [h.lower() for r in TRAVEL_ROUTES for h in (r[0], r[1])]:
            return ("SKIP %s: %r is not a route harbor" % (bot, dest))
        if bot not in bots:
            return "SKIP %s: not online (census)" % bot
        if _tele_coords(dest) is None:
            return "SKIP %s: %r is not a real teleport location (db-search)" % (bot, dest)
        canon = _tele_canonical(dest) or dest   # the row's own spelling
        order["cmd"] = "carriage %s" % canon
        order["_route"] = (dest, dest, "carriage")
        return None
    if low.startswith("rpg status"):
        # owner 2026-11-12: 'rpg status' is READ-ONLY on this build ("it
        # doesnt work on playerbots AT ALL... its only for looking at what a
        # bot is doing"); commands go through nc only (nc ? to read, then
        # -x/+y to adjust). Never sendable as a bot command.
        return ("SKIP %s: 'rpg status' is read-only on this build; adjust "
                "strategies with 'nc' instead (nc ? to read, then -x/+y)"
                % bot)
    if _lease_kind(bot) == "farm" and low.startswith("nc ") and "-new rpg" in low:
        _release_lease(bot)
        print("daemon: farm keeper for %s cancelled by a stand-down order" % bot)
    if low == "farm" or low.startswith("farm "):
        dest = cmd.strip().split(" ", 1)[1].strip() if " " in cmd.strip() else ""
        dest = ZONE_ABBREVIATIONS.get(dest.lower(), dest)
        if not dest:
            return "SKIP %s: farm needs a destination name" % bot
        canon = _resolve_dest(dest)
        coords = _tele_coords(canon) if canon else None
        if coords is None:
            return ("SKIP %s: %r is not a known location (db-search game_tele)"
                    % (bot, dest))
        dest = canon
        if bot not in bots:
            return "SKIP %s: not online (census)" % bot
        err = _lease_busy(bot)
        if err:
            return "SKIP %s: %s" % (bot, err)
        order["_farm"] = True
        order["_walk"] = (coords, _tele_canonical(dest) or dest)
        return None
    if low == "vendor" or low.startswith("vendor "):
        dest = cmd.strip().split(" ", 1)[1].strip() if " " in cmd.strip() else ""
        dest = ZONE_ABBREVIATIONS.get(dest.lower(), dest)
        if not dest:
            return "SKIP %s: vendor needs a destination name (a town with vendors)" % bot
        canon = _resolve_dest(dest)
        coords = _tele_coords(canon) if canon else None
        if coords is None:
            return ("SKIP %s: %r is not a known location (db-search game_tele)"
                    % (bot, dest))
        dest = canon
        if bot not in bots:
            return "SKIP %s: not online (census)" % bot
        err = _lease_busy(bot)
        if err:
            return "SKIP %s: %s" % (bot, err)
        order["_vendor"] = True
        order["_walk"] = (coords, _tele_canonical(dest) or dest)
        return None
    if low == "walk" or low.startswith("walk ") or low == "travel" or low.startswith("travel "):
        dest = cmd.strip().split(" ", 1)[1].strip() if " " in cmd.strip() else ""
        dest = ZONE_ABBREVIATIONS.get(dest.lower(), dest)
        if not dest:
            return "SKIP %s: walk/travel needs a destination name" % bot
        canon = _resolve_dest(dest)
        coords = _tele_coords(canon) if canon else None
        if coords is None:
            return ("SKIP %s: %r is not a known location (db-search game_tele)"
                    % (bot, dest))
        dest = canon
        if bot not in bots:
            return "SKIP %s: not online (census)" % bot
        err = _lease_busy(bot)
        if err:
            return "SKIP %s: %s" % (bot, err)
        if low.startswith("travel"):
            order["_travel"] = True
        order["_walk"] = (coords, _tele_canonical(dest) or dest)
        return None
    if is_master_cmd(cmd):
        all_bots = census(online_only=False)
        if bot not in all_bots:
            return "SKIP %s: not in census" % bot
        # the DB online flag is boot-reset/async (A5) and this build's
        # writes lag minutes on BOTH edges (live 2026-11-27: bring Ayla
        # online, ask to go offline 5s later -> 'already offline' while
        # she stood in-game; and the flag sticks ON for logged-out
        # bots). The GUI layer (web_gui api_mission) resolves flag/truth
        # disagreement with ITS OWN probe data before the order lands
        # here - validate keeps the plain census gate.
        if cmd.startswith("bot add") and all_bots[bot]["online"]:
            return "SKIP %s: already online" % bot
        if cmd.startswith("bot remove") and not all_bots[bot]["online"]:
            return "SKIP %s: already offline" % bot
        return None
    if bot not in bots:
        return "SKIP %s: not online (census)" % bot
    if not any(cmd == w or cmd.startswith(w + " ") for w in WHITELIST):
        return "SKIP %s: cmd not whitelisted: %r" % (bot, cmd)
    if cmd == "cast" or cmd.startswith("cast "):
        rest = cmd[4:].strip()
        if not rest:
            return "SKIP %s: cast needs a spell name" % bot
        m = re.match(r"^(.+?)\s+(\d+)$", rest)  # optional trailing repeat count
        spell = rest.strip().lower()
        try:
            allowed = [s.lower() for s in cast_list(bot, cast_jobs(bot))]
        except Exception as e:
            return "SKIP %s: cast refused (skills lookup failed: %s)" % (bot, e)
        if spell not in allowed and m:
            spell = m.group(1).strip().lower()
        if spell not in allowed:
            return "SKIP %s: cast spell not allowed for %s: %r" % (bot, bot, spell)
    return None


def send_order(bot, cmd, nowait=False):
    """The ONE send path: chat-tunnel send_command (paced, correlated, allowed
    roster only). Returns the tunnel's result; raises on refusal.
    nowait=True = fast-fail (instant busy refusal instead of queueing up
    to QUEUE_TIMEOUT) - for the operator's rapid-fire/read paths only;
    mission legs keep the default (their confirm legitimately waits).
    Boat/carriage orders ride the raw-dot passthrough as a GM '.tele name';
    the audit trail records them as what they ARE (a boat/zeppelin leg or a
    carriage), never as a generic send."""
    low = cmd.strip().lower()
    mark = "SENT"
    if low.startswith("boat "):
        mark = "BOAT"
    elif low.startswith("carriage "):
        mark = "CARRIAGE"
    elif low.startswith("travel "):
        mark = "TRAVEL"
    if _turn_aborted():
        print("daemon: send dropped - turn was aborted: %r" % ((bot, cmd),))
        return {"line": "(aborted turn - not sent)"}
    if not order_line(bot, cmd).startswith("."):
        cmd = cmd.replace("|", ";")   # WoW escape char - same garble as say()
    res = tunnel("send_command", bot=bot,
                cmd=(cmd if order_line(bot, cmd).startswith("/w")
                     else order_line(bot, cmd)), nowait=nowait)
    _audit(mark, res["line"])
    return res


def say(recipient, msg):
    """Whisper a toon through the tunnel (chunked to 200 chars). Guild answers
    ride the same whisper path: the tunnel's send contract is /w only
    (send-side /g is unverified on this client)."""
    msg = (msg or "").strip()
    if not msg:
        return
    msg = msg.replace("|", ";")   # | is WoW's escape char (|c...|r): a raw
    # pipe in an outgoing whisper garbles the line so the client drops it
    # (live 2026-11-10: every short whisper delivered, both replies containing
    # " | executed: " vanished - tunnel verdicts garbled/not_found)
    msg = msg.replace("\n", " ; ").replace("\r", "")   # multi-line whispers are
    # refused by the tunnel's command gate (live 2026-11-11: the truncated
    # '"""json\n{...}' reply died at 'chat-tunnel send_command refused')
    if _turn_aborted():
        print("daemon: whisper dropped - turn was aborted: %r" % ((recipient, msg[:80]),))
        return
    for i in range(0, len(msg), 200):
        send_order(recipient, msg[i:i + 200])


def _llm_fail_say(sender, e, channel):
    """Whisper the master why the LLM turn failed (timeout gets the GPU hint).
    One place, so both daemon call sites stay identical."""
    if "timed out" in str(e).lower():
        say(sender, "llm error at %s: %s did not answer within %ss (cold model or busy GPU - check `ollama ps`); try again"
            % (_STAGE["name"], MODEL, LLM_TIMEOUT))
    else:
        say(sender, "llm error at %s: %s" % (_STAGE["name"], e))


def expand_orders(orders, all_bots):
    """bot:"ALL" -> one order per watched toon. Never HANDPLAY, never Leo's
    shell account. Lets the LLM send one broadcast order instead of 25."""
    shell_pfx = SHELL_ACCOUNT.lower().rstrip("%")
    out = []
    for o in orders:
        if str(o.get("bot", "")).strip().lower() == "all":
            cmd = str(o.get("cmd", ""))
            for n in sorted(all_bots):
                if n.lower() in HANDPLAY:
                    continue
                if all_bots[n].get("account", "").lower().startswith(shell_pfx):
                    continue
                out.append({"bot": n, "cmd": cmd})
        else:
            out.append(o)
    return out


def execute(orders, bots, pace, dry, master=None):
    orders = expand_orders(orders, census(online_only=False))
    plan = []
    for o in orders:
        err = validate(o, bots)
        if err:
            print("  " + err)
            continue
        plan.append(o)
    if not plan:
        print("nothing executable")
        return None
    for o in plan:
        print("  -> " + order_line(str(o["bot"]), str(o["cmd"])))
    if dry:
        print("(dry-run: nothing sent; type 'go' to execute, 'skip' to discard)")
        return plan
    for o in plan:
        if "_walk" in o:
            err2 = _start_walk(o, master or o["bot"])
            verb = "travelling" if o.get("_travel") else "marching"
            print("  " + (err2 or "%s: %s -> %s" % (verb, o["bot"], o["_walk"][1])))
            continue
        try:
            res = send_order(str(o["bot"]), str(o["cmd"]))
            print("  sent: " + res["line"])
        except Exception as e:
            print("  send FAILED for %s: %s" % (o["bot"], e))
        if pace:
            time.sleep(pace)
    return plan



def submit_orders(orders, master=None, trusted=(), nowait=False):
    """Programmatic order seam (the web-gui mission forms - roadmap
    web-gui/2 contract, 2026-11-13): the SAME rails as execute() -
    expand_orders, validate(), the lease registry, mission threads,
    send_order - but with structured per-order results instead of prints.
    Nothing bypasses validate(): every refusal comes back as
    {"status": "refused", "detail": <the SKIP reason>}. Missions launched
    here run as threads in the CALLING process and send through the
    chat-tunnel service (process-agnostic); the shared lease file is what
    keeps the daemon and this caller from double-missioning a bot.

    trusted: toons the CALLER has live-verified (the web-gui's Tier-0
    reconciler: an answered position probe is proof of life). They join
    the online gate - the A5-stale DB flag alone must never hide a bot
    that just answered a probe (live 2026-11-16). Every other rail
    (whitelist, lease, membership...) applies unchanged.

    nowait: forwarded to send_order - the CALLER's manual button presses
    fast-fail on a busy bot instead of queueing behind its live pending
    (live 2026-12-02: 'the other commands tend to hang' - inspect probes
    skip the queue entirely, whispers did not). Mission threads started
    here keep their own blocking sends; only this entry seam's direct
    sends are affected."""

    bots = census(online_only=True)
    if trusted:
        allof = census(online_only=False)
        for t in trusted:
            n = str(t)
            if n not in bots and n in allof:
                bots[n] = allof[n]
    results = []
    for o in expand_orders(list(orders), census(online_only=False)):
        r = {"bot": str(o.get("bot", "")), "cmd": str(o.get("cmd", ""))}
        err = validate(o, bots)
        if err:
            r["status"], r["detail"] = "refused", err
        elif "_walk" in o:
            err2 = _start_walk(o, master or r["bot"])
            r["status"] = "refused" if err2 else "started"
            r["detail"] = err2 or ("%s -> %s" % (r["bot"], o["_walk"][1]))
        else:
            # send the POST-VALIDATE order: validate() REWRITES commands
            # (group remove -> 'leave' for bots, boat/carriage -> '.tele'
            # legs) - sending the pre-validate snapshot silently undid
            # every rewrite (live: disbands went out as GM removes)
            r["cmd"] = str(o.get("cmd", ""))
            try:
                res = send_order(str(o["bot"]), str(o["cmd"]), nowait=nowait)
                r["status"], r["detail"] = "sent", res["line"]
            except Exception as e:
                r["status"], r["detail"] = "failed", str(e)
        results.append(r)
    return results


def repl():
    bots = census()
    print("online bots: " + (", ".join("%s(lvl%s)" % (n, b["level"]) for n, b in bots.items()) or "NONE"))
    print("commands: <message to LLM> | census | go | skip | quit")
    messages = [{"role": "system", "content": SYSTEM}] + FEWSHOT
    pending = None
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line == "quit":
            break
        if line == "census":
            bots = census()
            print("online bots: " + (", ".join(bots) or "NONE"))
            continue
        if pending is not None and line == "go":
            execute(pending, census(), 2.0, dry=False)
            pending = None
            continue
        if pending is not None and line == "skip":
            print("discarded")
            pending = None
            continue
        messages.append({"role": "user", "content": line})
        try:
            raw = llm(messages)
        except Exception as e:
            print("llm error: %s" % e)
            messages.pop()
            continue
        messages.append({"role": "assistant", "content": raw})
        obj = parse_orders(raw)
        print(obj.get("reply") or raw)
        orders = obj.get("orders") or []
        if orders:
            pending = [dict(o) for o in orders]
            execute(pending, census(), 2.0, dry=True)


# confirm/discard words, used only in DIRECTOR_CONFIRM=1 mode (only matter while a plan is pending)
GO_WORDS = ("go", "do it", "confirm", "confirmed", "execute", "approved", "approve",
            "yes", "sure", "affirmative", "send it", "make it so")
SKIP_WORDS = ("skip", "no", "cancel", "abort", "discard", "negative", "belay that")


# bot master-report lines (mod-playerbots TellMaster formats, e.g.
# "Selling |cff..|Hitem:..|h[..]|h|r", "Using .. on self", "=== Inventory ===")
# - these are bot->master reports, never human orders; dropped on sight.
BOT_REPORT_RE = re.compile(r"^(selling|buying|using)\s+\|c|^===", re.I)

# Bot whisper lines that are ERRORS/refusals (not chatter/reports) - these get
# surfaced to the LLM as context (see daemon loop / BOTFB) so Leo can see that an
# order failed ("Unknown spell", "Only your master...", ...). Chatter and
# master-reports (BOT_REPORT_RE) are still dropped - answering those made the two
# layers talk and starved Ollama (seen live 2026-11-05).
BOT_ERROR_RE = re.compile(
    r"^(unknown spell|cannot cast|cast failed|only your master|no quest available|"
    r"not your bot|player (already logged in|is offline)|you are not allowed|"
    r"no player named|can't |unable to|not in (your|my) group|too far|out of range|"
    r"not enough mana|no target|invalid|target is)", re.I)

BOTFB = []      # ring of recent bot error whispers, shown in the roster system message
BOTFB_SEQ = [0]  # monotonic counter: lets the presence thread detect NEW errors

# ---- turn watchdog: stage tracking + hard abort -------------------------
# A whisper-triggered turn has MANY stages (roster -> llm -> queries -> llm
# -> sends -> reply) and any of them can stall. The old nudge only covered
# the LLM calls (live 2026-11-10: 75s of silence between the nudge and the
# 120s fail whisper). The worker thread updates _STAGE as it goes; the
# listener-side watchdog whispers progress naming the stage + elapsed time
# every STILL_WORKING seconds and abandons the turn at TURN_MAX.
_STAGE = {"name": "idle"}
_TOK = [0]           # turn token counter
_ABORTED = set()     # tokens of abandoned turns
_TL = threading.local()   # worker thread sets .token; say/send_order check it


def _stage(name):
    _STAGE["name"] = name


def _turn_aborted():
    tok = getattr(_TL, "token", None)
    return tok is not None and tok in _ABORTED


def _run_turn(worker, sender):
    """Run one turn's worker thread under the watchdog: repeating progress
    whispers (stage + elapsed) every STILL_WORKING, hard abort at TURN_MAX.
    The worker is a daemon thread with finite timeouts everywhere, so an
    abandoned turn dies on its own; its late whispers/sends are dropped by
    the token gate in say()/send_order()."""
    _TOK[0] += 1
    tok = _TOK[0]
    _ABORTED.discard(tok)

    def _wrap():
        _TL.token = tok
        try:
            worker()
        except Exception as e:
            print("daemon: turn crashed at stage %r: %s" % (_STAGE["name"], e))
            try:
                say(sender, "error at %s: %s" % (_STAGE["name"], e))
            except Exception:
                pass

    w = threading.Thread(target=_wrap, daemon=True)
    w.start()
    t0 = time.time()
    nxt = STILL_WORKING if STILL_WORKING > 0 else None
    while w.is_alive():
        w.join(1.0)
        if not w.is_alive():
            break
        el = time.time() - t0
        if TURN_MAX > 0 and el >= TURN_MAX:
            _ABORTED.add(tok)
            print("daemon: turn aborted - stuck at %r for %.0fs" % (_STAGE["name"], el))
            try:
                say(sender, "I'm stuck at '%s' (%.0fs) - dropping this one; "
                            "whisper me again." % (_STAGE["name"], el))
            except Exception:
                pass
            _stage("idle")
            return
        if nxt is not None and el >= nxt:
            try:
                say(sender, "still on it: %s (%.0fs)..." % (_STAGE["name"], el))
            except Exception:
                pass
            nxt += STILL_WORKING
    _stage("idle")


def _note_bot_error(sender, text):
    BOTFB.append("%s: %s" % (sender, text[:200]))
    del BOTFB[:-10]
    BOTFB_SEQ[0] += 1


_sender_acct_cache = {}  # name -> (checked_at, account name or None)

def _sender_account(name):
    """Account of a toon via db-search get_character (cached 5 min); None on
    error. Event senders are [A-Za-z]+ names, re-validated here."""
    if not re.fullmatch(r"[A-Za-z]+", name):
        return None
    now = time.time()
    key = name.lower()
    hit = _sender_acct_cache.get(key)
    if hit and now - hit[0] < 300:
        return hit[1]
    try:
        row = _char_row(name)
        acct = row[1] if row else None
    except Exception:
        acct = None
    _sender_acct_cache[key] = (now, acct)
    return acct


def _is_bot_sender(name):
    """True if the sender's ACCOUNT is a bot account or Leo's shell account.
    Structural and DB-only (via db-search)."""
    acct = _sender_account(name)
    if not acct:
        return False  # DB down: the auth-list and line-filter gates still apply
    a = acct.lower()
    bot_pfx = ACCOUNT_LIKE.lower().rstrip("%")
    master_pfx = MASTER_ACCOUNT.lower().rstrip("%")
    shell_pfx = SHELL_ACCOUNT.lower().rstrip("%")
    return (a.startswith(bot_pfx) and not a.startswith(master_pfx)) or a.startswith(shell_pfx)


# ---------------------------------------------------------------------------
# Presence heartbeat (single-brain rule, docs/services-roadmap.md 2026-11-10):
# the LLM is the ONLY decision-maker about game state. This thread decides
# NOTHING - it gathers facts and, when something needs attention (state
# change or a standing alarm like "wanted-online but Leo is down"), it hands
# the facts to the LLM as a heartbeat turn. The LLM's orders flow through
# the SAME validated pipeline as human orders (parse_orders -> execute);
# service control goes through a strict allowlist. Every heartbeat and every
# executed order lands in daemon.log + audit.log - one brain, visible.
# ---------------------------------------------------------------------------

WATCHDOG_CONF = os.environ.get("DIRECTOR_WATCHDOG_CONF",
                               os.path.expanduser("~/.leo-watchdog.conf"))

def _wd_conf():
    cfg = {"ON_H": "8", "OFF_H": "22",
           "GROUP": "Cecil Rydia Shadow Vivi Aeris Aerith",
           "AUTORITUAL": "1", "AUTORITUAL_CLEAR": "1",
           "RITUAL_ACCOUNTS": "I_WAS_HERE2ND I_WAS_HERE3RD I_WAS_HERE4TH I_WAS_HERE5TH",
           "RITUAL_BOTS": "Golbez"}
    try:
        with open(WATCHDOG_CONF) as f:
            for ln in f:
                ln = ln.split("#", 1)[0].strip()
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    if k.strip() in cfg:
                        cfg[k.strip()] = v.strip()
    except OSError:
        pass
    return cfg

def _svc_state():
    r = subprocess.run(["systemctl", "--user", "is-active", "leo"],
                       capture_output=True, text=True)
    return r.stdout.strip()

def _presence_facts(cfg):
    """One read of the world: (leo_online, group_online, wanted, svc).
    A DB hiccup reads as leo_online=1/wanted=1 - never alarm on a blind DB."""
    try:
        leo = 1 if _char_online(LEO) else 0
    except Exception:
        leo = 1
    group_on = 0
    for n in str(cfg["GROUP"]).split():
        if not re.fullmatch(r"[A-Za-z]+", n):
            continue
        try:
            if _char_online(n):
                group_on += 1
        except Exception:
            pass
    hour = time.localtime().tm_hour
    wanted = 1 if (int(cfg["ON_H"]) <= hour < int(cfg["OFF_H"])) or group_on else 0
    return leo, group_on, wanted, _svc_state()

def _hb_condition(facts, state):
    """What (if anything) needs the LLM's attention this tick.
    ("", False) = nothing; (text, True) = state change (fires immediately);
    (text, False) = standing alarm (re-fires rate-limited)."""
    leo, group_on, wanted, svc, new_errors = facts
    sig = (leo, svc, wanted)
    if state.get("prev_sig") is None:
        state["prev_sig"] = sig
        state["off_streak"] = 0
        return "", False
    if sig != state["prev_sig"]:
        state["prev_sig"] = sig
        state["off_streak"] = 0
        return ("state change (Leo online flag %d, leo service '%s', wanted %d)" % sig,
                True)
    if new_errors:
        # a bot errored since the last tick - the LLM decides what to do about
        # it (revive/remaster/ignore); this thread only reports the fact
        return ("%d new bot error whisper(s) surfaced (see below)" % new_errors,
                True)
    if wanted and svc != "active":
        return ("wanted-online (policy hours / group) but leo service is '%s'" % svc,
                False)
    if wanted and svc == "active" and leo == 0:
        state["off_streak"] = state.get("off_streak", 0) + 1
        if state["off_streak"] >= 2:
            state["off_streak"] = 0
            return ("leo service active but server says Leo offline twice "
                    "(zombie candidate)", False)
    return "", False

HB_MIN_INTERVAL = 300.0   # a standing alarm re-notifies at most every 5 min
LONER = int(os.environ.get("DIRECTOR_LONER", "1"))
PATROL = int(os.environ.get("DIRECTOR_PATROL", "1"))
PATROL_MINS = float(os.environ.get("DIRECTOR_PATROL_MINS", "3"))
HB_CONV = []              # heartbeat conversation (system prompt added lazily)

def _hb_system(cfg):
    return (
        "You are the operator's single brain for this WoW bot server (Leo is "
        "your voice in-game). This is an AUTOMATED PRESENCE HEARTBEAT: no human "
        "sent this. You decide what to do about Leo's presence and the bots. "
        "Standing operator policy: Leo should be online during hours %s-%s "
        "server time, or whenever any of the hand-play toons (%s) is online; "
        "outside that Leo stays logged out. After Leo logs in, freshly "
        "logged-in bots AUTO-JOIN his group (hurting XP) - clear them with "
        "whisper 'leave' orders, and bring bots online with the ritual recipe "
        "below. Ritual recipe: master cmds 'bot addaccount <account>' for %s "
        "plus 'bot add <name>' for %s. Reply with your JSON object as usual; "
        "reply is ignored (no human reads it), only orders act. Service "
        "control order: {\"service\": \"leo\", \"cmd\": \"start\"} with cmd one "
        "of start|stop|restart - use it instead of whisper orders for Leo's "
        "own session. Orders from heartbeats execute immediately (validated); "
        "if nothing needs doing, return empty orders."
        % (cfg["ON_H"], cfg["OFF_H"], cfg["GROUP"],
           " ".join(str(cfg["RITUAL_ACCOUNTS"]).split()),
           " ".join(str(cfg["RITUAL_BOTS"]).split())))

def _hb_msg(facts, cond, cfg):
    leo, group_on, wanted, svc, new_errors = facts
    members = []
    try:
        members = group_members(LEO)
    except Exception:
        pass
    lines = ["PRESENCE HEARTBEAT - attention needed: %s" % cond,
             "Leo online flag: %d" % leo,
             "leo service: %s" % svc,
             "hour policy wanted-online: %s (hand-play group online: %d)" % (wanted, group_on)]
    if members:
        lines.append("Leo's current group members: %s" % ", ".join(members))
    if BOTFB:
        lines.append("Recent bot error whispers: %s" % "; ".join(BOTFB[-3:]))
    return "\n".join(lines)

def _hb_exec_service(order):
    svc = str(order.get("service", ""))
    cmd = str(order.get("cmd", ""))
    if svc != "leo" or cmd not in ("start", "stop", "restart"):
        return "SKIP: bad service order %r (only leo start|stop|restart)" % order
    subprocess.run(["systemctl", "--user", cmd, "leo"], capture_output=True)
    with open(AUDIT, "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + "HB SERVICE %s %s\n" % (cmd, svc))
    return "service %s %s executed" % (cmd, svc)

def _hb_turn(facts, cond, cfg):
    global HB_CONV
    if not HB_CONV:
        HB_CONV = [{"role": "system", "content": _hb_system(cfg)}]
    HB_CONV.append({"role": "user", "content": _hb_msg(facts, cond, cfg)})
    raw = llm_retry(HB_CONV)
    HB_CONV.append({"role": "assistant", "content": raw})
    del HB_CONV[1:-8]
    obj = parse_orders(raw)
    orders = obj.get("orders") or []
    svc_orders = [o for o in orders if isinstance(o, dict) and "service" in o]
    bot_orders = [o for o in orders if isinstance(o, dict) and "service" not in o]
    print("presence heartbeat: %s | LLM orders: %d bot, %d service"
          % (cond, len(bot_orders), len(svc_orders)))
    for o in svc_orders:
        print("presence heartbeat: %s" % _hb_exec_service(o))
    if bot_orders:
        sent = execute(bot_orders, census(), 1.0, dry=False)
        print("presence heartbeat: executed %d bot order(s)" % (len(sent) if sent else 0))

def _patrol(state):
    """Standing policy (owner 2026-11-13: 'check every few minutes if a toon
    is offline, bring it online and tell it to level'): the fleet stays
    online and grinding. Evidence-based two-phase - an offline unit gets
    'bot add' this round; the grind arm goes out only AFTER census confirms
    the unit is in world (a whisper sent before login lands nowhere). Units
    with an active mission lease are left alone (their mission owns them),
    and so are hand-play toons and shell accounts. The grind arm is sent
    ONLY to units the patrol itself brought online - the rest of the fleet is
    never touched."""
    if time.time() - state.get("last_patrol", 0) < PATROL_MINS * 60:
        return
    state["last_patrol"] = time.time()
    try:
        bots = census(online_only=False)
    except Exception:
        return
    shell_pfx = SHELL_ACCOUNT.lower().rstrip("%")
    pending = state.setdefault("pending_arms", set())
    adds, arms = [], []
    for name, info in sorted(bots.items()):
        if name.lower() in HANDPLAY or info.get("account", "").lower().startswith(shell_pfx):
            continue
        if _lease_kind(name):
            continue
        if not info.get("online") and name not in pending:
            adds.append({"bot": name, "cmd": "bot add"})
            pending.add(name)
        elif info.get("online") and name in pending:
            # operator 2026-12-02: the grind arm is the mod's own
            # '/w <bot> grind' function, not the nc strategy line
            arms.append({"bot": name, "cmd": "grind"})
            pending.discard(name)
    for o in adds:
        print("presence: patrol - %s is offline; bringing it online" % o["bot"])
    for o in arms:
        print("presence: patrol - %s confirmed online; arming its grind cycle"
              % o["bot"])
    if adds:
        execute(adds, census(online_only=False), 1.0, dry=False)
    if arms:
        execute(arms, census(online_only=False), 1.0, dry=False)


def _enforce_loner():
    """Standing policy (owner 2026-11-12: 'Leo keeps forgetting to kick bots out
    of his party'): LEO SOLOS - no bot may linger in his group. Every presence
    tick, each member gets the validated 'group remove' order; the rail does a
    LIVE DB membership check, rewrites bot members to the 'leave' whisper, and
    refuses Leo himself. The LLM is still told the member list at heartbeat
    time - but the policy never depends on model discretion."""
    try:
        members = group_members(LEO)
    except Exception:
        return []
    kicked = []
    for name in members:
        o = {"bot": name, "cmd": "group remove"}
        err = validate(o, census(online_only=False))
        if err:
            print("presence: loner policy %s" % err)
            continue
        try:
            res = send_order(str(o["bot"]), str(o["cmd"]))
            kicked.append(res["line"])
            with open(AUDIT, "a") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + "HB LONER %s\n"
                        % res["line"])
        except Exception as e:
            print("presence: loner kick failed for %s: %s" % (name, e))
    if kicked:
        print("presence: loner policy - %d member(s) out of Leo's group: %s"
              % (len(kicked), "; ".join(kicked)))
    return kicked


def presence_loop(interval=30.0):
    cfg = _wd_conf()
    state = {"prev_sig": None, "off_streak": 0, "last_err_seq": BOTFB_SEQ[0]}
    print("presence: heartbeat up - facts only, the LLM decides (policy hours "
          "%s-%s, group '%s')" % (cfg["ON_H"], cfg["OFF_H"], cfg["GROUP"]))
    last_hb = 0.0
    while True:
        try:
            if LONER:
                _enforce_loner()
            if PATROL:
                _patrol(state)
            leo, group_on, wanted, svc = _presence_facts(cfg)
            new_errors = max(0, BOTFB_SEQ[0] - state["last_err_seq"])
            if new_errors:
                state["last_err_seq"] = BOTFB_SEQ[0]
            facts = (leo, group_on, wanted, svc, new_errors)
            cond, changed = _hb_condition(facts, state)
            if cond and (changed or time.time() - last_hb >= HB_MIN_INTERVAL):
                last_hb = time.time()
                _hb_turn(facts, cond, cfg)
        except Exception as e:
            print("presence: poll error: %s" % e)
        time.sleep(interval)

def _turn(sender, channel, text, convs, pending):
    """One whisper-triggered LLM turn (roster -> llm -> queries -> llm ->
    orders -> reply). Runs inside _run_turn's worker thread: _STAGE names
    the current step for the watchdog's progress/abort whispers."""
    conv = convs.setdefault(sender, [])
    # rebuild each turn: persona first, last 10 history turns, then a
    # FRESH full roster (online+offline) as its own system message
    # right before the user text so the model cannot miss it
    history = [m2 for m2 in conv if m2["role"] != "system"][-10:]
    conv[:] = [{"role": "system", "content": GENERAL}]
    conv.extend(history)
    conv.append({"role": "user", "content": text})
    _stage("roster")
    try:
        t0 = time.time()
        roster_msg = ("Live roster (name, account, level, map, status): "
                      + roster_text(census(online_only=False)))
        try:
            roster_msg += "\nLeo's group: " + group_text(LEO)
        except Exception as e:
            roster_msg += "\nLeo's group: lookup failed (%s)" % e
        if BOTFB:
            roster_msg += "\nRecent bot error whispers: " + "; ".join(BOTFB[-5:])
        conv.insert(len(conv) - 1, {"role": "system", "content": roster_msg})
        _stage("thinking")
        reply = llm_retry(_with_fewshot(conv))
        print("daemon: llm answered in %.1fs" % (time.time() - t0))
        if DEBUG:
            print("daemon: raw llm reply: %r" % reply[:800])
    except Exception as e:
        conv.pop()
        _llm_fail_say(sender, e, channel)
        return
    conv.append({"role": "assistant", "content": reply})
    obj = parse_orders(reply)
    qs = [q for q in (obj.get("queries") or []) if isinstance(q, dict)][:3]
    if qs:
        # one read-only DB round: results go back to the LLM, whose
        # NEXT reply (final text + orders) is the one acted on
        say(sender, "one moment, checking the ledgers.")
        _stage("queries")
        results = run_queries(qs, census(online_only=False))
        conv.append({"role": "system", "content":
                     "DB query results (read-only):\n" + results +
                     "\nGive your final reply now, with orders if any - "
                     "the master asked for an ACTION, so if the checks "
                     "passed, the orders that execute it MUST be in this "
                     "reply; describing without ordering is a failure. "
                     "(Further queries this turn are ignored.)"})
        _stage("thinking (final)")
        try:
            reply = llm_retry(_with_fewshot(conv))
            if DEBUG:
                print("daemon: raw llm reply (post-queries): %r" % reply[:800])
        except Exception as e:
            conv.pop()
            _llm_fail_say(sender, e, channel)
            return
        conv.append({"role": "assistant", "content": reply})
        obj = parse_orders(reply)
    msg = (obj.get("reply") or reply).strip()
    if not msg:
        # gemma sometimes returns empty output; never suffer silence
        print("daemon: empty LLM reply from %s for %s" % (MODEL, sender))
        msg = "(the model returned an empty reply - raw: %r)" % reply
    orders = obj.get("orders") or []
    sent, skips = [], []
    if orders:
        _stage("orders")
        orders = expand_orders(orders, census(online_only=False))
        bots = census()
        for o in orders:
            err = validate(o, bots)
            (skips.append(err) if err else sent.append(o))
        if skips:
            msg += " | " + "; ".join(skips)
        if sent:
            if CONFIRM:
                pending[sender] = sent
                msg += (" | plan: " + "; ".join(order_line(str(o["bot"]), str(o["cmd"])) for o in sent)
                        + " - whisper me 'go' to execute, 'skip' to drop.")
            else:
                # auto-execute: validation is the safety net, no ritual
                for o in sent:
                    if "_walk" in o:
                        err2 = _start_walk(o, sender)
                        if err2:
                            msg += " | " + err2
                        elif o.get("_farm"):
                            msg += " | farming: %s is off to gather in %s" % (o["bot"], o["_walk"][1])
                        elif o.get("_travel"):
                            msg += " | travelling: %s is on the way to %s" % (o["bot"], o["_walk"][1])
                        else:
                            msg += " | marching: %s is on the way to %s" % (o["bot"], o["_walk"][1])
                        continue
                    try:
                        res = send_order(str(o["bot"]), str(o["cmd"]))
                        msg += " | executed: " + res["line"]
                    except Exception as e:
                        msg += " | send FAILED: %s" % e
    print("daemon -> %s: %s (turn %.1fs)" % (sender, msg, time.time() - t0))
    _stage("reply")
    say(sender, msg)


def daemon():
    # single-instance guard: a second daemon would double-answer every whisper
    lock_fd = os.open(os.path.join(HERE, "daemon.lock"), os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("another director.py daemon is already running (daemon.lock); not starting")
    sys.stdout = _StampedStdout(sys.stdout)
    authed = masters()
    print("daemon: Leo is listening (facts: db-search on %s; sends/replies: "
          "chat-tunnel on %s). masters: %s"
          % (DBSEARCH_SOCK, TUNNEL_URL, ", ".join(sorted(authed))))
    if CONFIRM:
        print("daemon: orders are HELD until you whisper 'go' (DIRECTOR_CONFIRM=0 = auto-execute).")
    else:
        print("daemon: WARNING - orders execute IMMEDIATELY (DIRECTOR_CONFIRM=0); "
              "only the validate() rails apply.")
    print("whisper Leo, or say his name in guild chat. Ctrl-C to stop.")
    threading.Thread(target=presence_loop, daemon=True).start()
    pending = {}       # sender -> [order dicts]  (raw {"bot","cmd"} dicts so the
                       # confirm path can re-validate against a FRESH census)
    convs = {}         # sender -> [messages]
    # chat-tunnel owns /tmp/leo.log; the daemon consumes its event feed with
    # the event id as a monotonic cursor. Start at the current tail (the old
    # `tail -n 0` semantics): skip the backlog, then long-poll for new lines.
    try:
        cursor = tunnel("get_events_since", after_id=0, limit=1000)["last_id"]
    except Exception as e:
        sys.exit("daemon: chat-tunnel not reachable at %s (%s) - it must be up "
                 "before the daemon" % (TUNNEL_URL, e))
    while True:
        try:
            batch = tunnel("wait_for_events", after_id=cursor, timeout=25,
                           limit=200, http_timeout=SVC_TIMEOUT + 30)
        except Exception as e:
            print("daemon: tunnel read error: %s - retrying in 2s" % e)
            time.sleep(2)
            continue
        cursor = batch["last_id"]
        for ev in batch["events"]:
            sender = None
            try:
                if ev["direction"] != "reply":
                    continue          # our own sends (sent events) - not input
                sender, channel, text = ev["sender"], ev["channel"], (ev["command"] or "").strip()
                if channel not in ("whisper", "guild"):
                    continue
                if sender in ("Leo", "System") or not text:
                    continue
                if sender.lower() not in authed:
                    print("daemon: [%s] (%s): dropped - not an authed master" % (sender, channel))
                    continue
                if _is_bot_sender(sender):
                    # bots whisper their master (Leo) their "Selling/Using X"
                    # reports and RP chatter; answering them makes the two LLM
                    # layers talk to each other and starved Ollama (seen live
                    # 2026-11-05). Dropped structurally via the account check -
                    # EXCEPT error/refusal lines (BOT_ERROR_RE), which are surfaced
                    # to the LLM as context in the roster message (BOTFB) so Leo
                    # can see an order failed and correct course.
                    if BOT_ERROR_RE.match(text):
                        _note_bot_error(sender, text)
                        print("daemon: [%s] bot error surfaced to LLM context: %s" % (sender, text[:120]))
                    else:
                        print("daemon: [%s] (%s): dropped - sender account is a bot/shell account" % (sender, channel))
                    continue
                if BOT_REPORT_RE.match(text):
                    print("daemon: [%s] (%s): dropped - bot master-report line" % (sender, channel))
                    continue
                if channel == "guild" and "leo" not in text.lower():
                    continue
                if len(text) > 300:
                    say(sender, "line too long (max 300 chars) - ignored.")
                    continue
                print("daemon: [%s] (%s): %s" % (sender, channel, text))
                if ACKS:
                    say(sender, random.choice(ACKS))
                low = text.lower().strip()
                if CONFIRM and low in GO_WORDS and sender in pending:
                    plan = pending.pop(sender)
                    sent = execute(plan, census(), 1.0, dry=False, master=sender)
                    if sent:
                        say(sender, "executed: " + "; ".join(order_line(o["bot"], o["cmd"]) for o in sent))
                    else:
                        say(sender, "plan no longer executable - discarded.")
                    continue
                if CONFIRM and low in SKIP_WORDS and sender in pending:
                    pending.pop(sender)
                    say(sender, "plan discarded.")
                    continue
                _run_turn(lambda: _turn(sender, channel, text, convs, pending),
                          sender)
            except Exception as e:
                print("daemon event error: %s" % e)
                if sender:
                    # never drop a turn silently: the master must know we choked
                    try:
                        say(sender, "error: %s" % e)
                    except Exception:
                        pass


def run_file(path, go, pace):
    with open(path) as f:
        data = json.load(f)
    if isinstance(data, dict):
        if "orders" not in data:
            sys.exit("orders file has no 'orders' key")
        orders = data["orders"]
    else:
        orders = data
    execute(orders, census(), pace, dry=not go)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["chat", "run", "census", "group", "daemon"])
    ap.add_argument("file", nargs="?")
    ap.add_argument("--go", action="store_true", help="actually send (default dry-run)")
    ap.add_argument("--pace", type=float, default=2.0)
    args = ap.parse_args()
    if args.mode == "census":
        for n, b in census().items():
            print(n, b)
    elif args.mode == "group":
        print(group_text(args.file or LEO))
    elif args.mode == "run":
        if not args.file:
            sys.exit("run needs a JSON file")
        run_file(args.file, args.go, args.pace)
    elif args.mode == "daemon":
        daemon()
    else:
        repl()
