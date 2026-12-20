#!/usr/bin/env python3
"""open_waits.py — questions between sessions that nobody answered, and messages that never left.

Sessions forget each other: a question is read and not answered, or a send fails and the sender
moves on. This reads the local Claude transcripts (no model, no tokens, read-only) and lists:

  FAILED   a SendMessage that was refused and never sent again with the same text
  UNREAD   a question that has not turned up in any transcript here
  SILENT   a question the other session received, worked on after, and never wrote back about
  IDLE     a question the other session received, with no work since

"Delivery not confirmed" is NOT listed: of 628 such sends between 2026-11-29 and 12-20, 624 had
arrived. SILENT does not mean forgotten: the receiver may have done the work without saying so.
Look at its latest turns before asking again.

Usage:
  open_waits.py [--hours 48] [--min-age 60] [--session TEXT] [--json]

  --hours    how far back to look (default 48)
  --min-age  minutes a question may stay open before it is listed (default 60)
  --session  only waits where this text is in the sender's or receiver's name or id

Only the last TAIL_MB of each transcript is read. Sessions on another machine are covered only if
their transcript is mirrored here. Output quotes messages: keep it local. Exit: 0 none, 1 some, 2 usage.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time

ROOT = os.path.expanduser("~/.claude/projects")
TAIL_MB = 48
PEER = re.compile(r"<cross-session-message ([^>]*)>(.*?)(?:</cross-session-message>|$)", re.S)
FAILS = ("Not delivered to", "Message not delivered", "No agent is named", "No agent named",
         "agents are named", "Failed to send")


def key(text: str) -> str:
    return re.sub(r"\W", "", text)[:80]


def stamp(value) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def lines(path: str, tail: int):
    with open(path, "rb") as f:
        size = f.seek(0, 2)
        f.seek(max(0, size - tail))
        if size > tail:
            f.readline()
        yield from f


def strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from strings(v)


def read(root: str, since: float, tail: int = TAIL_MB * 1_000_000):
    """-> sends [{id,s,t,to,text,failed}], got {key: [(t, session)]}, active {session: last t}, names"""
    sends, got, active, names = {}, {}, {}, {}
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != "subagents"]
        for name in files:
            path = os.path.join(folder, name)
            if not name.endswith(".jsonl") or os.stat(path).st_mtime < since:
                continue
            sid = name[:-6]
            for raw in lines(path, tail):
                if b"api-request" in raw[:400]:
                    continue
                peer, call = b"cross-session-message" in raw, b'"assistant"' in raw
                result = b"tool_use_id" in raw and b"essage" in raw
                if not (peer or call or result):
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                t = stamp(rec.get("timestamp"))
                if t is None or t < since:
                    continue
                msg = rec.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
                if rec.get("type") == "assistant":
                    active[sid] = max(t, active.get(sid, 0))
                    for b in blocks:
                        tool = b.get("name", "")
                        if b.get("type") == "tool_use" and (tool == "SendMessage" or tool.endswith("send_message")):
                            x = b.get("input") or {}
                            text = str(x.get("message") or x.get("text") or "")
                            if text:
                                sends.setdefault(b.get("id"), {
                                    "s": sid, "t": t, "to": str(x.get("to") or x.get("session_id")),
                                    "text": text, "failed": ""})
                    continue
                answers = [b for b in blocks if b.get("type") == "tool_result"]
                for b in answers:
                    if b.get("tool_use_id") in sends:
                        out = " ".join(strings(b.get("content")))
                        if any(f in out for f in FAILS):
                            sends[b["tool_use_id"]]["failed"] = re.sub(r"\s+", " ", out)[:160]
                if answers:
                    continue
                for s in strings(rec):
                    for m in PEER.finditer(s):
                        at = dict(re.findall(r'([\w-]+)="([^"]*)"', m.group(1)))
                        got.setdefault(key(m.group(2)), []).append((t, sid, at.get("from-name") or ""))
    return list(sends.values()), got, active, names


def waits(sends, got, active, names, now: float, min_age: float):
    pair, out = {}, []
    sends = sorted(sends, key=lambda s: s["t"])
    sent_ok = {}
    for s in sends:
        hits = sorted(g for g in got.get(key(s["text"]), []) if g[1] != s["s"] and g[0] >= s["t"] - 5)
        s["got"] = hits[0] if hits else None
        if hits:
            names[s["s"]] = hits[0][2] or names.get(s["s"], "")
            pair.setdefault((s["s"], hits[0][1]), []).append(s["t"])
        if not s["failed"]:
            sent_ok.setdefault(key(s["text"]), []).append(s["t"])
    for s in sends:
        age = now - s["t"]
        if age < min_age:
            continue
        state, other = None, s["to"]
        if s["got"]:
            at, who, _ = s["got"]
            other = who
            if "?" not in s["text"] or any(t > at for t in pair.get((who, s["s"]), [])):
                continue
            state = "SILENT" if active.get(who, 0) > at + 60 else "IDLE"
        elif s["failed"]:
            if any(t > s["t"] for t in sent_ok.get(key(s["text"]), [])):
                continue
            state = "FAILED"
        elif "?" in s["text"] and s["to"].startswith(("local_", "bridge:", "uds:")):
            state = "UNREAD"
        if state:
            out.append({"state": state, "hours": round(age / 3600, 1),
                        "from": names.get(s["s"]) or s["s"], "from_id": s["s"],
                        "to": names.get(other) or other, "to_id": other,
                        "text": re.sub(r"\s+", " ", s["text"])[:200], "why": s["failed"]})
    return sorted(out, key=lambda w: -w["hours"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--hours", type=float, default=48)
    ap.add_argument("--min-age", type=float, default=60)
    ap.add_argument("--session", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--root", default=ROOT)
    a = ap.parse_args(argv)
    if not os.path.isdir(a.root):
        print(f"open_waits: no transcripts at {a.root}", file=sys.stderr)
        return 2
    now = time.time()
    found = waits(*read(a.root, now - a.hours * 3600), now, a.min_age * 60)
    want = a.session.lower()
    found = [w for w in found if want in " ".join((w["from"], w["from_id"], w["to"], w["to_id"])).lower()]
    if a.json:
        print(json.dumps(found, ensure_ascii=False, indent=1))
    else:
        for w in found:
            print(f"{w['state']:7}{w['hours']:6.1f} h  {w['from'][:40]} -> {w['to'][:40]}\n"
                  f"         {w['text']}" + (f"\n         refused: {w['why']}" if w["why"] else ""))
        print(f"open_waits: {len(found)} open in the last {a.hours:g} h")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
