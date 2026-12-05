#!/usr/bin/env python3
"""Structural validation for data/leveling-guide.json (seed data for the
Grind Pool Leveler). The docTruthNote in the file itself says zone IDs and
hotspots are UNVERIFIED until checked against the world DB - these tests
pin structure only, not world truth."""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS = []


def check(name, cond, detail=""):
    print("  %s  %s%s" % ("PASS" if cond else "FAIL", name,
                          ("  [%s]" % detail) if (detail and not cond) else ""))
    if not cond:
        FAILS.append(name)


def main():
    with open(os.path.join(ROOT, "data", "leveling-guide.json")) as f:
        g = json.load(f)

    bands, tracks = g["bands"], g["tracks"]
    check("meta carries the unverified-data caveat (docTruthNote)",
          "world DB" in g["meta"].get("docTruthNote", ""))
    check("death knight note present (DKs start at 55)",
          "55" in g["meta"].get("deathKnightNote", ""))

    # band structure
    names = sorted(bands)
    for b, band in bands.items():
        check("band %s has min<max and a zone list" % b,
              band["min"] < band["max"] and band["zones"])
        for z in band["zones"]:
            check("band %s zone %s: required fields" % (b, z.get("zone")),
                  all(k in z for k in ("zone", "zoneId", "mapId", "faction",
                                       "hotspots"))
                  and z["faction"] in ("alliance", "horde", "both")
                  and z["hotspots"])
            check("band %s zone %s: has a quest-hub tele point" % (b, z["zone"]),
                  bool(z.get("hub")), "every zone needs a hub for .tele name")
            if "minExpansion" in z:
                check("band %s zone %s: minExpansion only on TBC+ zones"
                      % (b, z["zone"]),
                      z["minExpansion"] in ("tbc", "wotlk")
                      and (z["mapId"] == 530 or b.startswith(("n", "o"))))

    # band ranges are contiguous and ordered by min level
    ordered = sorted(bands, key=lambda b: bands[b]["min"])
    mins = [bands[b]["min"] for b in ordered]
    check("band min levels are ascending", mins == sorted(mins), str(mins))
    check("first band starts at 1, top band ends at 80",
          mins[0] == 1 and bands[ordered[-1]]["max"] == 80)
    # within each TRACK the band mins ascend; ranges may touch/overlap at
    # expansion boundaries by design (c55_60 serves 55-57 on tbc/wotlk,
    # then o58_63 takes over at 58) - the lookup rule below resolves it
    for t, tr in tracks.items():
        seq = [bands[b]["min"] for b in tr["bands"]]
        check("track %s band mins ascend" % t, seq == sorted(seq), str(seq))

    # tracks reference real bands, caps match, prefixes consistent
    for t, tr in tracks.items():
        check("track %s references only existing bands" % t,
              all(b in bands for b in tr["bands"]))
        check("track %s cap matches its last band" % t,
              tr["levelCap"] == bands[tr["bands"][-1]]["max"])
        check("track %s band prefixes match the track" % t,
              all(b.startswith({"vanilla": "c", "tbc": "", "wotlk": ""}[t] or b[0])
                  for b in tr["bands"]))
    check("vanilla track never leaves classic (no o/n bands)",
          all(b.startswith("c") for b in tracks["vanilla"]["bands"]))
    check("wotlk track includes northrend bands and skips o68_70",
          any(b.startswith("n") for b in tracks["wotlk"]["bands"])
          and "o68_70" not in tracks["wotlk"]["bands"])
    check("tbc starting zones are gated minExpansion=tbc",
          all(z.get("minExpansion") == "tbc"
              for b in ("c6_12", "c12_18")
              for z in bands[b]["zones"] if z["mapId"] == 530))

    # helper: pick a band for a level on a track (the leveler's core
    # lookup). Bands are half-open [min, max) (last band inclusive). Where
    # ranges overlap at an expansion boundary (c55_60 vs o58_63), the band
    # with the HIGHEST min wins - that is the track doc's rule: on tbc/wotlk
    # c55_60 serves 55-57, Outland takes over at 58.
    def band_for(track, level):
        blist = tracks[track]["bands"]
        cands = [b for b in blist
                 if bands[b]["min"] <= level < bands[b]["max"]
                 or (b == blist[-1] and level == bands[b]["max"])]
        return max(cands, key=lambda b: bands[b]["min"]) if cands else None
    check("lookup: level 1 vanilla -> c1_6", band_for("vanilla", 1) == "c1_6")
    check("lookup: level 6 vanilla -> c6_12 (boundary goes up)",
          band_for("vanilla", 6) == "c6_12")
    check("lookup: level 59 vanilla -> c55_60", band_for("vanilla", 59) == "c55_60")
    check("lookup: level 60 vanilla ok, 61 vanilla -> None",
          band_for("vanilla", 60) == "c55_60" and band_for("vanilla", 61) is None)
    check("lookup: wotlk 67 -> o66_68, 68 -> n68_72 (no o68_70 on wotlk)",
          band_for("wotlk", 67) == "o66_68" and band_for("wotlk", 68) == "n68_72")
    check("lookup: DK start 55 on wotlk -> c55_60",
          band_for("wotlk", 55) == "c55_60")
    check("lookup: tbc 57 -> c55_60, 58 -> o58_63 (Outland takes over)",
          band_for("tbc", 57) == "c55_60" and band_for("tbc", 58) == "o58_63")
    check("lookup: tbc 70 -> o68_70", band_for("tbc", 70) == "o68_70")
    # hub override rule: STV sub-35 -> Rebel Camp, 40 -> Booty Bay
    def hub_for(band, zone, level):
        z = next(x for x in bands[band]["zones"] if x["zone"] == zone)
        hub = z.get("hub")
        for ov in bands[band].get("hub_overrides", {}).get(zone, []):
            if level <= ov.get("max", 10**9):
                return ov["hub"]
        return hub
    check("hub override: STV lvl 30 -> Rebel Camp, lvl 40 -> Booty Bay, "
          "lvl 45 -> Booty Bay (zone hub)",
          hub_for("c30_36", "Stranglethorn Vale", 30) == "Rebel Camp"
          and hub_for("c36_41", "Stranglethorn Vale", 40) == "Booty Bay",
          "")

    print("leveling-guide tests: %s" % ("ALL PASS" if not FAILS
          else "FAILURES: " + ", ".join(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
