#!/usr/bin/env python3
"""Presence-heartbeat tests (READ-ONLY rule, operator 2026-12-06).

The presence thread is now a pure OBSERVER: it gathers facts and logs
them. ALL unsolicited pushes were removed - no loner party-kicks, no
patrol bot-add/grind arms, no heartbeat LLM turns. Every order comes
from an explicit operator press (web GUI button / daemon whisper).
These tests pin that removal: the push machinery must not exist, and the
presence loop source must contain no calls to it.
Run: python3 tests/test_presence.py
"""
import inspect
import os
import sys
import time

_T0 = time.time()

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import director  # noqa: E402  (module import runs no DB calls)

FAILS = []


def check(name, cond, detail=""):
    if cond:
        print("PASS  %s" % name)
    else:
        print("FAIL  %s: %s" % (name, detail))
        FAILS.append(name)


# 1. the push machinery is GONE (zombie-kill: not just disabled, deleted)
for fn in ("_enforce_loner", "_patrol", "_hb_turn", "_hb_condition",
           "_hb_msg", "_hb_exec_service", "_hb_system"):
    check("director has no %s (unsolicited-push machinery removed)" % fn,
          not hasattr(director, fn), "still present")
for var in ("LONER", "PATROL", "PATROL_MINS", "HB_CONV", "HB_MIN_INTERVAL"):
    check("director has no %s flag" % var,
          not hasattr(director, var), "still present")

# 2. the presence loop is read-only: it may gather facts and log, but it
# must never call a sender/executor
src = inspect.getsource(director.presence_loop)
for banned in ("_enforce_loner", "_patrol", "_hb_turn", "execute(",
               "send_order", "submit_orders"):
    check("presence_loop never calls %s" % banned, banned not in src, src[:200])
check("presence_loop still gathers facts (_presence_facts)",
      "_presence_facts" in src, "")
check("presence_loop still logs new bot errors as facts only",
      "NOT acted on" in src, "")

# 3. the fact gatherer itself is a pure read (no sends)
fsrc = inspect.getsource(director._presence_facts)
check("_presence_facts never sends (no tunnel send calls)",
      "send_order" not in fsrc and "submit_orders" not in fsrc, "")

print("presence read-only tests: %s in %.1fs"
      % (("ALL PASS" if not FAILS else "FAILURES: " + ", ".join(FAILS)),
         time.time() - _T0))
sys.exit(1 if FAILS else 0)
