#!/usr/bin/python3 -I
"""Per-site lock for the user's shared Chrome (claude-in-chrome).

Why: a site keeps one login cookie per browser profile. All sessions that drive the user's
Chrome share that profile, so one session's logout or dev-login silently ends another session's
logged-in test on the same site (E3077, 2026-12-11). Take this lock before logging in, logging
out or testing a logged-in flow on a site in the shared Chrome; release it when done. The
built-in browser pane keeps its own cookies and needs no lock.

Usage:
  browser_lock.py take SITE --holder NAME --minutes N
  browser_lock.py renew SITE --holder NAME --minutes N
  browser_lock.py check SITE --holder NAME
  browser_lock.py release SITE --holder NAME
  browser_lock.py status [SITE]

SITE is a short name or host (lowercase letters, digits, '.', '-', '_'), e.g. `polis-staging`.
NAME is the session's name as other sessions see it (e.g. `PDR-00`), so a refused session knows
whom to ask. The lock is a lease, not a pid lock: a Claude session runs each command in a fresh
shell, so no pid outlives the call. A lease runs at most 240 minutes; `renew` extends it. An
expired lease is free: the next `take` replaces it atomically (only one of two racing takers
wins). Exit codes: 0 granted / held by NAME, 1 refused / not held, 2 usage.
"""
import json
import os
import re
import sys
import time

MAX_MIN = 240
SITE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:-]{0,79}$")


class Refused(Exception):
    pass


class Usage(Exception):
    pass


class Cfg:
    def __init__(self, home, now=time.time):
        self.dir = os.path.join(home, "agent", "run", "browser-lock")
        self.now = now

    def path(self, site):
        return os.path.join(self.dir, site + ".json")


def read(cfg, site):
    try:
        with open(cfg.path(site)) as f:
            h = json.load(f)
        float(h["until"]); str(h["holder"])
        return h
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        return {"holder": "?", "until": float("inf"), "since": 0, "unreadable": True}


def describe(cfg, site, h):
    if h.get("unreadable"):
        return "%s: lock file %s is unreadable; fix by hand" % (site, cfg.path(site))
    left = (h["until"] - cfg.now()) / 60
    state = "%d min left" % max(0, round(left)) if left > 0 else "EXPIRED (free to take)"
    return "%s: held by %s since %s, %s" % (
        site, h["holder"], time.strftime("%Y-%m-%d %H:%M", time.localtime(h.get("since", 0))), state)


def _write_excl(cfg, site, holder, minutes):
    os.makedirs(cfg.dir, exist_ok=True)
    try:
        fd = os.open(cfg.path(site), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise Refused("%s: taken by another session a moment ago; run status" % site)
    now = cfg.now()
    with os.fdopen(fd, "w") as f:
        json.dump({"holder": holder, "since": now, "until": now + minutes * 60}, f)


def take(cfg, site, holder, minutes):
    h = read(cfg, site)
    if h is not None:
        # An unreadable lock reads as held forever (until=inf), so it is never taken over.
        if h["holder"] == holder and h["until"] > cfg.now():
            raise Refused("%s: already held by you; use renew" % site)
        if h["until"] > cfg.now():
            raise Refused(describe(cfg, site, h) + "; ask %s, or wait" % h["holder"])
        # Expired: move it aside. Of two racing takers only one rename succeeds.
        tomb = cfg.path(site) + ".expired-%d-%d" % (os.getpid(), int(cfg.now() * 1000))
        try:
            os.rename(cfg.path(site), tomb)
        except FileNotFoundError:
            raise Refused("%s: another session took the expired lease a moment ago; run status" % site)
        os.remove(tomb)
    _write_excl(cfg, site, holder, minutes)


def held_by(cfg, site, holder):
    h = read(cfg, site)
    return h is not None and not h.get("unreadable") and h["holder"] == holder and h["until"] > cfg.now()


def renew(cfg, site, holder, minutes):
    if not held_by(cfg, site, holder):
        h = read(cfg, site)
        raise Refused("%s: not held by %s (%s); take it instead" % (
            site, holder, "free" if h is None else describe(cfg, site, h)))
    h = read(cfg, site)
    h["until"] = cfg.now() + minutes * 60
    tmp = cfg.path(site) + ".tmp-%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(h, f)
    os.replace(tmp, cfg.path(site))


def release(cfg, site, holder):
    h = read(cfg, site)
    if h is None:
        raise Refused("%s: already free" % site)
    if h.get("unreadable") or h["holder"] != holder:
        raise Refused(describe(cfg, site, h) + "; not yours to release")
    os.remove(cfg.path(site))


def status(cfg, site=None):
    sites = [site] if site else sorted(
        n[:-5] for n in (os.listdir(cfg.dir) if os.path.isdir(cfg.dir) else []) if n.endswith(".json"))
    lines = []
    for s in sites:
        h = read(cfg, s)
        lines.append("%s: free" % s if h is None else describe(cfg, s, h))
    return lines or ["no site locks"]


def parse(argv):
    if not argv or argv[0] not in ("take", "renew", "check", "release", "status"):
        raise Usage()
    cmd, rest = argv[0], argv[1:]
    if cmd == "status":
        if len(rest) > 1:
            raise Usage()
        if rest and not SITE_RE.match(rest[0]):
            raise Usage()
        return cmd, (rest[0] if rest else None), None, None
    if not rest or not SITE_RE.match(rest[0]):
        raise Usage()
    site, o, i = rest[0], {}, 1
    while i < len(rest):
        if rest[i] in ("--holder", "--minutes") and i + 1 < len(rest) and rest[i] not in o:
            o[rest[i]] = rest[i + 1]
            i += 2
        else:
            raise Usage()
    holder = o.get("--holder")
    if not holder or not NAME_RE.match(holder):
        raise Usage()
    minutes = None
    if cmd in ("take", "renew"):
        try:
            minutes = float(o["--minutes"])
        except (KeyError, ValueError):
            raise Usage()
        if not 0 < minutes <= MAX_MIN:
            raise Usage()
    elif "--minutes" in o:
        raise Usage()
    return cmd, site, holder, minutes


def main(argv, cfg=None):
    try:
        cmd, site, holder, minutes = parse(argv)
    except Usage:
        print(__doc__, file=sys.stderr)
        return 2
    cfg = cfg or Cfg(os.path.expanduser("~"))
    try:
        if cmd == "status":
            print("\n".join(status(cfg, site)))
            return 0
        if cmd == "check":
            ok = held_by(cfg, site, holder)
            print("%s: held by %s" % (site, holder) if ok else "%s: NOT held by %s" % (site, holder))
            return 0 if ok else 1
        {"take": lambda: take(cfg, site, holder, minutes),
         "renew": lambda: renew(cfg, site, holder, minutes),
         "release": lambda: release(cfg, site, holder)}[cmd]()
        print("%s: %s by %s%s" % (site, {"take": "taken", "renew": "renewed", "release": "released"}[cmd],
                                  holder, "" if cmd == "release" else " for %g min" % minutes))
        return 0
    except Refused as e:
        print("browser_lock: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
