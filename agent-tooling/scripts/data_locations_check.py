#!/usr/bin/env python3
"""Check the central data-locations record (what is where, and whether each copy counts).

Usage: data_locations_check.py [PATH_TO_TSV] [--today YYYY-MM-DD] [--no-fs] [--registry REGISTRY_JSON ...] [--data-root DIR]
       data_locations_check.py [PATH_TO_TSV] --before-delete DATASET_ID@LOCATION[#EXACT_PATH] [...]
Default TSV: ~/agent/notes/data-locations/DATA-LOCATIONS.tsv  (public-text: ok, documented default, also in AGENTS.md)
Only that canonical register is read: a TSV at any other path is refused, whatever it holds (P047).
Exit 0 = clean (warnings allowed), 1 = errors found, 2 = file missing, unreadable or not canonical.

Rules: agent-tooling/storage-rules.md (finalized with Lodewijk 2026-11-26).
- a copy counts if status=present and it was verified byte-level; a toolforge row never counts
  (scratch only, Lodewijk 2026-12-07); one copy per location, and hf-private + hf-public are ONE
  location (hf);
- tier: not recreatable (paper-output, irreplaceable, pii) needs 2 locations; 1-copy tier
  (input/derived/cache with a TESTED rebuild recipe) needs 1, and the drive alone is enough;
  tier unknown (no tested recipe): at delete time 1 counting copy must remain and it must be off the
  Mac (D50, Lodewijk 2026-12-08); its last copy goes only by a recorded delete-exception (his sudo list);
- a rebuild recipe counts only when its text records a test: "tested YYYY-MM-DD: <how, result>"
  (D-1201-14, Lodewijk 2026-12-02). Any other text, including "(not tested)", is a note, not a recipe;
- paths under ~/Data_pii are never touched by agents; Lodewijk's own check is the verification;
- a dataset whose rows are all removed is an ERROR unless a row note records the decision,
  "retired: <E1234 | D-1201-14 | D42 | P044>" at the start of the note or of a "|" segment
  (any case; "NOT retired: E1" does not count), or it is a cache with a tested recipe (P044).

--before-delete (WDR-00 lesson 2026-11-19; P026 2026-11-25): before deleting a copy, count the
counting copies that would REMAIN. One line per target:
  OK    the minimum remains and the copies that make it were verified under 7 days ago;
  ASK   the minimum remains but a needed check is older than 7 days (WARNING over 30): ask Lodewijk;
  BLOCK below the minimum, or the target row itself is unverified, or (mac/drive, with --fs) its
        size on disk differs from the register. A row note "delete-exception: <ruling>" lifts
        the minimum. Exit 0 only when every target is OK; exit codes then reflect only the gate.
  A location holding two copies (old + v2 HF repo, two drive folders) is BLOCKed until the target
  names one: DATASET_ID@LOCATION#<its exact path> (P047, 2026-12-05). The path must equal the
  row's path; text that is only part of a path is refused and the paths it is part of are
  listed (E2651, 2026-12-06: a selector also matched "...-v2" and gave 21 false BLOCKs).
  KEEP marks BLOCK (E1728; storage policy v5 M3 item 4):
  - a mark is the upper-case word KEEP anywhere in the target row's note ("KEEP: vintage",
    "... | KEEP until X"), glued forms included ("on KEEP-NO-FREE", hague's own list;
    "MUST-KEEP", "KEEP_UNTIL_X", "KEEPS"; full-width letters count). It is not a mark when a
    letter or digit is glued on its left ("SAFEKEEPING") or a lower-case letter on its right;
    "keep" in lower case is not a mark. Only the target rows count.
    PROVISIONAL: the match rule is not ruled yet (v5 section 7 point 3);
  - who lifts (D42, Lodewijk 2026-12-06): a mark set on Lodewijk's instruction only he; a mark
    a director set itself, that director; logged. The lift is written in place of the mark as
    "KEEP-LIFTED YYYY-MM-DD by <lifter> (set by <setter>)[: <ref>]" and counts only when
    <lifter> is <setter>. With no "(set by ...)" the setter is unknown, and only Lodewijk lifts
    it. The lift date must be a real date, not after today. Any other lift text still BLOCKs.
    The register note is the log. Lifter and setter are what the note says: nothing checks
    who wrote it (panel M5, open);
  - an entry named KEEP (file, folder or link) in the target folder, in any folder above it or
    below it, or above where a linked target points (a lease) BLOCKs a mac or drive target. Where a lease cannot be looked for, the target
    BLOCKs and says so: with --no-fs, a path agents may not read, a relative path, a path that
    is not there (drive not mounted), a folder below that cannot be read or a KEEP entry that
    cannot be looked at. "~" is expanded. KEEP is checked before the verify reasons.
"""
import argparse
import csv
import json
import os
import re
import sys
import unicodedata
from datetime import date, datetime

COLUMNS = ["dataset_id", "project", "owner", "what", "class", "location", "path", "bytes",
           "sha256_manifest", "verified_at", "verified_how", "keep_register", "rebuild",
           "status", "updated_at", "updated_by", "note"]
LOCATIONS = {"mac", "drive", "hague", "hf-private", "hf-public", "toolforge", "github", "other"}
CLASSES = {"paper-output", "irreplaceable", "input", "derived", "cache", "pii"}
STATUSES = {"present", "moving", "removed"}
NEEDS_TWO = {"paper-output", "irreplaceable", "pii"}
DRIVE_ROOT = "/Volumes/Research"
FRESH_DAYS = 7     # storage-rules: a check under 7 days old is good enough at delete time
STALE_DAYS = 30    # older than this: ask with an extra warning; also warned in the overview
AGENT_DENIED = (os.path.expanduser("~/Data_pii"),)  # public-text: ok (documented denied path)
MOVING_DAYS = 2
# verified_at means a byte-level check (P017: size checks were once recorded as verification).
# t5_bucket_deposit.py verify downloads every bucket file back and sha256-compares it locally
# (read 2026-11-07, script sha 4912fe40c9a7); its pass line is "BUCKET VERIFIED" (Lodewijk, 2026-11-07).
# t5_cday_ship.py downloads each shard back and sha256-compares it as it ships, then checks the
# manifest; its BUCKET.VERIFIED line reads "N files sha256 OK manifest <sha>" (Lodewijk, 2026-11-08).
# verify_public_deposit.py downloads every manifest file back from the public bucket and sha256-compares
# it (read 2026-11-27, script sha 35269aefdd20); its pass line is "<where>: N/N verified by sha256", exit 0.
BYTE_CHECK = re.compile(r"sha\d*sum|shasum|md5|b3sum|rsync\s+[^;]*--checksum|lfs|\bdiff\b|\bcmp\b"
                        r"|t5_bucket_deposit\.py verify\b[^;]*BUCKET VERIFIED"
                        r"|t5_cday_ship\.py\b[^;]*\d+ files sha256 OK manifest [0-9a-f]{8}"
                        r"|verify_public_deposit\.py\b[^;]*?\b(\d+)/\1 verified by sha256(?!, \d+ problem)", re.I)
DEFAULT_TSV = os.path.expanduser("~/agent/notes/data-locations/DATA-LOCATIONS.tsv")  # public-text: ok (documented default)
# P047 part 2: the only register this tool reads. Tests replace this module attribute; there is no flag.
CANONICAL_TSV = DEFAULT_TSV


def parse_date(text):
    return datetime.strptime(text[:10], "%Y-%m-%d").date()


def place(row):
    """The location a copy counts at: HF private and public are one location."""
    return "hf" if row["location"] in ("hf-private", "hf-public") else row["location"]


TESTED_RECIPE = re.compile(r"(?<![\w-])tested \d{4}-\d{2}-\d{2}\b", re.I)
UNTESTED = re.compile(r"\bnot tested\b|\buntested\b", re.I)


def tested_recipe(text):
    """D-1201-14: rebuild text counts only if it records a dated test and does not say it is untested."""
    return bool(TESTED_RECIPE.search(text or "")) and not UNTESTED.search(text or "")


def has_recipe(ds_rows):
    return any(tested_recipe(r["rebuild"]) for r in ds_rows)


def tier(ds_rows):
    """'nr' (2 copies), '1c' (1 copy) or 'unknown' (counts as nr when deleting)."""
    classes = {r["class"] for r in ds_rows}
    if classes & NEEDS_TWO:
        return "nr"
    return "1c" if has_recipe(ds_rows) else "unknown"  # a cache without a recipe is unknown too


def denied(path):
    return any(path == d or path.startswith(d + "/") for d in AGENT_DENIED)


def size_on_disk(path):
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            fp = os.path.join(root, f)
            if not os.path.islink(fp):
                total += os.path.getsize(fp)
    return total


def byte_checked(row):
    return bool(row["verified_at"]) and bool(BYTE_CHECK.search(row["verified_how"]))


def counts(row):
    """A copy counts: present, verified byte-level, and not on Toolforge.

    Toolforge is scratch only (Lodewijk 2026-12-07, E2775): a toolforge row records where data
    sits, never a copy, verified or not and whatever its keep_register says.
    """
    if row["status"] != "present" or not byte_checked(row) or row.get("_gone"):
        return False
    if row["location"] == "toolforge":
        return False
    return True


def check(rows, today, check_fs=True):
    errors, warnings = [], []
    by_id = {}
    for n, row in enumerate(rows, start=2):
        where = "line %d (%s @ %s)" % (n, row.get("dataset_id", "?"), row.get("location", "?"))
        bad = []
        if not row["dataset_id"]:
            bad.append("empty dataset_id")
        if row["location"] not in LOCATIONS:
            bad.append("unknown location %r" % row["location"])
        if row["class"] not in CLASSES:
            bad.append("unknown class %r" % row["class"])
        if row["status"] not in STATUSES:
            bad.append("unknown status %r" % row["status"])
        if row["bytes"] and not row["bytes"].isdigit():
            bad.append("bytes not a whole number: %r" % row["bytes"])
        for col in ("verified_at", "updated_at"):
            if row[col]:
                try:
                    parse_date(row[col])
                except ValueError:
                    bad.append("bad date in %s: %r" % (col, row[col]))
        if row["location"] == "toolforge" and row["keep_register"] not in ("yes", "no"):
            bad.append("toolforge row needs keep_register yes/no")
        if bad:
            errors.append("%s: %s" % (where, "; ".join(bad)))
            continue
        by_id.setdefault(row["dataset_id"], []).append(row)
        if row["verified_at"] and not byte_checked(row):
            errors.append("%s: verified_at set but verified_how names no byte-level check "
                          "(sha256sum -c, shasum -c, md5, rsync --checksum, lfs, diff, cmp, t5_bucket_deposit.py verify … BUCKET VERIFIED, "
                          "t5_cday_ship.py … N files sha256 OK manifest <sha>): %r; "
                          "a size check is not verification, does not count" % (where, row["verified_how"]))

        if row["status"] == "present" and check_fs and row["location"] in ("mac", "drive") \
                and denied(row["path"]):
            warnings.append("%s: not agent-readable (%s); counts on Lodewijk's own check"
                            % (where, row["path"]))
        elif row["status"] == "present" and check_fs and row["location"] in ("mac", "drive"):
            link = row["path"].rstrip("/")
            if os.path.islink(link) and not os.path.exists(link):
                # 2026-11-08: 9 laptop "copies" were links into a failing drive (Lodewijk, D-1108-05).
                row["_gone"] = True
                errors.append("%s: path is a broken link (-> %s); it is not a copy" % (where, os.readlink(link)))
            elif not os.path.exists(row["path"]):
                if row["location"] == "drive" and not os.path.isdir(DRIVE_ROOT):
                    warnings.append("%s: drive not mounted, path not checked" % where)
                else:
                    row["_gone"] = True
                    warnings.append("%s: path missing, does not count: %s" % (where, row["path"]))
            elif row["location"] == "mac" and os.path.islink(link) and \
                    os.path.realpath(link).startswith("/Volumes/"):
                warnings.append("%s: mac path is a link to %s; record that location instead"
                                % (where, os.path.realpath(link)))
        if row["status"] == "present":
            if not row["verified_at"]:
                warnings.append("%s: never verified, does not count as a copy" % where)
            elif (today - parse_date(row["verified_at"])).days > STALE_DAYS:
                warnings.append("%s: last verified %s (> %d days)" % (where, row["verified_at"], STALE_DAYS))
        if row["status"] == "moving" and row["updated_at"]:
            if (today - parse_date(row["updated_at"])).days > MOVING_DAYS:
                warnings.append("%s: 'moving' since %s" % (where, row["updated_at"]))

    for ds, ds_rows in sorted(by_id.items()):
        counting = [r for r in ds_rows if counts(r)]
        classes = {r["class"] for r in ds_rows}
        t = tier(ds_rows)
        if not any(r["status"] in ("present", "moving") for r in ds_rows):
            # P044: a delete without the gate set the last row to removed and nothing said so.
            if not (classes <= {"cache"} and has_recipe(ds_rows)) \
                    and not any(RETIRED.search(r["note"]) for r in ds_rows):
                errors.append("%s: every row is removed and no row records the decision "
                              "(note \"retired: <E…|D-…|P…>\"); were all copies lost?" % ds)
            continue
        if not counting:
            if classes <= {"cache"} and has_recipe(ds_rows):
                continue
            errors.append("%s: no counting copy (present + verified%s)" % (
                ds, "; toolforge is scratch and never counts" if any(r["location"] == "toolforge" for r in ds_rows) else ""))
            continue
        places = sorted({place(r) for r in counting})  # P025: one copy per location; HF is one
        if t == "nr" and len(places) < 2:
            errors.append("%s: %s needs two counting copies, has %d (%s)" % (
                ds, "/".join(sorted(classes & NEEDS_TWO)), len(places), ", ".join(places)))
        elif t == "unknown" and len(places) < 2:
            untested = any(r["rebuild"] and r["rebuild"] != "none" for r in ds_rows)
            warnings.append("%s: single copy (%s), tier unknown (%s): owner assigns a "
                            "tier; at delete time it needs 1 copy off the Mac (D50)" % (
                                ds, ", ".join(places),
                                "rebuild text is not a tested recipe ('tested YYYY-MM-DD: ...')" if untested
                                else "no rebuild recipe"))
    return errors, warnings


EXCEPTION = re.compile(r"delete-exception:\s*([^;|]+)", re.I)
# A retirement opens a note segment ("... | retired: E1781"); "NOT retired: E1" is not one (M10).
RETIRED = re.compile(r"(?:^|\|)\s*retired:\s*(?:E\d+|D-\d{4}-\d+|D\d+|P\d+)\b", re.I)
# Any upper-case KEEP not glued to a letter or digit on its left or a lower-case letter on its
# right: KEEP-NO-FREE, MUST-KEEP, KEEP_UNTIL_X, KEEPS are marks; SAFEKEEPING is not. Fail-closed
# (panel M6). Notes are NFKC-normalised first, so full-width ＫＥＥＰ is KEEP. KEEP-LIFTED is no
# mark; keep_marks() checks it on its own.
KEEP_MARK = re.compile(r"(?<![A-Za-z0-9])KEEP(?!-LIFTED(?![\w-]))(?![a-z])")
KEEP_LIFT = re.compile(r"(?<![A-Za-z0-9])KEEP-LIFTED(?![\w-])(?:\s+(\d{4}-\d{2}-\d{2})\s+by\s+([^\s:;|,()]+)"
                       r"(?:\s*\(set by\s+([^\s:;|,()]+)\))?)?")
LODEWIJK = "Lodewijk"  # D42: lifts marks set on his instruction, and marks whose setter is unrecorded
KEEP_LEASE = "KEEP"


def keep_marks(r, today=None):
    """Why the row's note keeps it (E1728), or None. See the module docstring for the rule."""
    note = unicodedata.normalize("NFKC", r["note"])
    if KEEP_MARK.search(note):
        return "KEEP mark in the row's note"
    for m in KEEP_LIFT.finditer(note):
        if not m.group(1):
            return "KEEP-LIFTED without 'YYYY-MM-DD by <lifter> (set by <setter>)', not a logged lift"
        try:
            when = parse_date(m.group(1))
        except ValueError:
            return "KEEP-LIFTED date %s is not a real date, not a logged lift" % m.group(1)
        if today and when > today:
            return "KEEP-LIFTED date %s is in the future, not a logged lift" % m.group(1)
        lifter, setter = m.group(2).rstrip("."), m.group(3) and m.group(3).rstrip(".")
        if setter is None:
            if lifter.lower() != LODEWIJK.lower():
                return ("KEEP mark lifted by %s, setter not recorded: only %s lifts it (D42)"
                        % (lifter, LODEWIJK))
        elif lifter.lower() != setter.lower():
            return "KEEP mark not lifted by the one who set it (by %s, set by %s; D42)" % (lifter, setter)
    return None


def keep_lease(path):
    """(lease file, None) if a KEEP lease covers path, (None, why) if it could not be looked for,
    (None, None) if there is none. A lease covers the folder itself, every folder above it and
    every folder below it: rm -r on the target takes those too (panel review of 17f09f7, M2).
    Fail-closed (M1): a relative path, or one that is not there (drive not mounted, path gone),
    cannot be searched, so it is reported, never read as "no lease"."""
    p = os.path.expanduser(path)
    if not os.path.isabs(p):
        return None, "path %r is not absolute" % path
    if not os.path.lexists(p):
        return None, "%s is not reachable (drive not mounted, or path gone)" % path
    p = p.rstrip("/") or "/"
    real = os.path.realpath(p)
    if os.path.isdir(p):
        errs = []
        for root, dirs, files in os.walk(p, onerror=errs.append):
            if KEEP_LEASE in files or KEEP_LEASE in dirs:
                return os.path.join(root, KEEP_LEASE), None
        if errs:
            return None, "cannot read %s under the target" % getattr(errs[0], "filename", p)
    # above the path as written and, for a link, above where it points (panel M9)
    for start in [p] + ([real] if real != p else []):
        d = start if os.path.isdir(start) else os.path.dirname(start)
        while True:
            f = os.path.join(d, KEEP_LEASE)
            try:
                os.lstat(f)  # any kind of entry is a lease: a file, a folder, a dangling link
                return f, None
            except (FileNotFoundError, NotADirectoryError):
                pass
            except OSError as e:
                return None, "cannot look for %s (%s)" % (f, e.strerror or e)
            if d == os.path.dirname(d):
                break
            d = os.path.dirname(d)
    return None, None


def before_delete(rows, targets, today=None, check_fs=False):
    """For each "dataset_id@location" target: (ok, line). Run after check(), which marks
    rows whose path is gone. All targets are removed together before counting."""
    today = today or date.today()
    out = []
    gone = set()  # id() of the rows being deleted (P047: per row, not per location)
    parsed = []
    for t in targets:
        # P047 (2026-12-05): two hf-private repos (old + v2) were one "location", so deleting the
        # old repo also "deleted" v2. "#<its exact path>" names the one copy when a location has several.
        head, _, sel = t.partition("#")
        ds, sep, loc = head.rpartition("@")
        live = [r for r in rows if r["dataset_id"] == ds and r["location"] == loc
                and r["status"] != "removed"]
        # E2651: exact path only; a substring of two sibling paths selected both.
        picked = [r for r in live if r["path"].rstrip("/") == sel.rstrip("/")] if sel else live
        parsed.append((t, ds, loc, sep, sel, live, picked))
        if picked and (sel or len({r["path"].rstrip("/") for r in live}) <= 1):
            gone.update(id(r) for r in picked)
    for t, ds, loc, sep, sel, live, targets_live in parsed:
        ds_rows = [r for r in rows if r["dataset_id"] == ds]
        if not sep or not ds_rows:
            out.append((False, "BLOCK %s: no such dataset_id@location in the register" % t))
            continue
        if not live:
            out.append((False, "BLOCK %s: no live row at %s to delete" % (t, loc)))
            continue
        paths = sorted({r["path"].rstrip("/") or "/" for r in live})  # "/v/a" and "/v/a/" are one path
        if not sel and len(paths) > 1:
            out.append((False, "BLOCK %s: %d live copies at %s (%s); name the one to delete as "
                        "%s@%s#<its exact path, as listed>" % (t, len(live), loc, " | ".join(paths), ds, loc)))
            continue
        if not targets_live:
            near = [p for p in paths if sel in p]
            out.append((False, "BLOCK %s: no live row at %s whose exact path is %r; %s" % (
                t, loc, sel, ("it is part of %d path(s): %s; name one by its exact path"
                              % (len(near), " | ".join(near))) if near else
                "live path(s) there: %s" % " | ".join(paths))))
            continue
        left_rows = [r for r in ds_rows if id(r) not in gone and counts(r)]
        best = {}  # P025: one copy per location (HF is one), the freshest row stands for it
        for r in left_rows:
            if place(r) not in best or r["verified_at"] > best[place(r)]["verified_at"]:
                best[place(r)] = r
        left = sorted(best.values(), key=lambda r: r["verified_at"], reverse=True)
        names = ", ".join(sorted(best)) or "none"
        line = "deletes %s @ %s%s; remaining verified copies: %s (%d)" % (
            ds, loc, (" [path %s]" % sel) if sel else "", names, len(left))
        # E1728: KEEP marks and leases. A mark on another row of the dataset does not block this one.
        # Checked before the verify reasons (panel M7): a kept copy is told so, not told to re-verify.
        marks = [why for r in targets_live for why in [keep_marks(r, today)] if why]
        kept = list(marks)
        for r in targets_live:
            if r["location"] not in ("mac", "drive"):
                continue
            if denied(os.path.expanduser(r["path"])):
                # M4: agents may not read there, so no lease can be seen; that is not "no lease"
                kept.append("KEEP lease not checked: %s is not agent-readable; Lodewijk checks it" % r["path"])
            elif not check_fs:
                kept.append("KEEP lease not checked (--no-fs); run with the file system")
            else:
                lease, why = keep_lease(r["path"])
                if lease:
                    kept.append("KEEP lease %s" % lease)
                elif why:
                    kept.append("KEEP lease not checked: " + why)
        if kept:
            kept = list(dict.fromkeys(kept))  # one line per reason, not per row (M8)
            lift = ("; only the one who set a mark lifts it (D42), logged in the note as "
                    "KEEP-LIFTED YYYY-MM-DD by <lifter> (set by <setter>)") if marks else ""
            out.append((False, "BLOCK %s; %s%s" % (line, "; ".join(kept), lift)))
            continue
        # P026: never approve deleting an object nobody has checked, or one that changed on disk.
        unchecked = [r for r in targets_live if not byte_checked(r)]
        if unchecked:
            out.append((False, "BLOCK " + line + "; the target copy is not verified, so what it holds "
                        "is unknown: verify it first"))
            continue
        moved = None
        for r in targets_live:
            if check_fs and r["location"] in ("mac", "drive") and r["bytes"] and not denied(r["path"]) \
                    and os.path.exists(r["path"]):
                on_disk = size_on_disk(r["path"])
                if on_disk != int(r["bytes"]):
                    moved = "on disk %d B, register %s B" % (on_disk, r["bytes"])
        if moved:
            out.append((False, "BLOCK " + line + "; the target changed: " + moved + "; re-verify first"))
            continue
        exc = next((m.group(1).strip() for r in ds_rows for m in [EXCEPTION.search(r["note"])] if m), None)
        tr = tier(ds_rows)
        need = 2 if tr == "nr" else 1  # D50 (2026-12-08): tier unknown needs 1, off the Mac
        label = {"nr": "not recreatable", "1c": "1-copy tier",
                 "unknown": "tier unknown: 1 copy off the Mac (D50)"}[tr]
        # D50: for tier unknown only a copy off the Mac satisfies the minimum; Mac copies do not.
        enough = [r for r in left if place(r) != "mac"] if tr == "unknown" else left
        if {r["class"] for r in ds_rows} <= {"cache"} and has_recipe(ds_rows):
            need, label = 0, "cache, rebuildable"
        if len(enough) < need and not exc:
            if tr == "unknown" and left:
                why = "no counting copy off the Mac would remain (only: %s)" % ", ".join(
                    sorted({place(r) for r in left}))
            else:
                why = "nothing would remain" if not left else "%d would remain" % len(left)
            out.append((False, "BLOCK %s; %s, needs %d (%s; or a recorded delete-exception)"
                        % (line, why, need, label)))
            continue
        note = "; recorded exception: " + exc if len(enough) < need else "; " + label
        used = enough[:need] if len(enough) >= need else enough
        ages = [(today - parse_date(r["verified_at"])).days for r in used]
        oldest = max(ages) if ages else 0
        if oldest > STALE_DAYS:
            out.append((False, "ASK   %s%s; WARNING: a needed check is %d days old (> %d): ask Lodewijk, "
                        "with this warning, or re-verify" % (line, note, oldest, STALE_DAYS)))
        elif oldest > FRESH_DAYS:
            out.append((False, "ASK   %s%s; a needed check is %d days old (> %d): ask Lodewijk or "
                        "re-verify" % (line, note, oldest, FRESH_DAYS)))
        else:
            out.append((True, "OK    " + line + note))
    return out


PLAIN_PATH = re.compile(r"^[^*(){}\s+]+$")  # after brace expansion: skip globs and annotated paths
BRACE = re.compile(r"\{([^{}]*,[^{}]*)\}")
NOT_LIVE = ("removed", "partially_removed")  # registry copy fields that mean "no longer all there"


def expand_braces(path):
    """data/{a,b}/x -> [data/a/x, data/b/x] (any number of groups, no nesting)."""
    m = BRACE.search(path)
    if not m:
        return [path]
    out = []
    for alt in m.group(1).split(","):
        out += expand_braces(path[:m.start()] + alt.strip() + path[m.end():])
    return out


def norm(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


def repo_root(path):
    """The checkout that holds the data: for a git worktree, its main checkout
    (worktrees hold no gitignored data; WDR-00, 2026-11-08)."""
    d = os.path.dirname(os.path.abspath(path))
    while d != os.path.dirname(d):
        dot_git = os.path.join(d, ".git")
        if os.path.isdir(dot_git):
            return d
        if os.path.isfile(dot_git):
            with open(dot_git, encoding="utf-8") as fh:
                line = fh.read().strip()
            m = re.match(r"gitdir:\s*(.+?)/\.git/worktrees/[^/]+/?$", line)
            return m.group(1) if m else d
        d = os.path.dirname(d)
    return os.path.dirname(os.path.abspath(path))


def registry_check(reg_path, rows, check_fs=True, data_root=None):
    """Cross-check a project registry.json (artifacts with copies[]) against the TSV.

    DATA-LOCATIONS.tsv is the master for where copies are (Lodewijk, 2026-11-08, D-1108-05).
    Flags: a registry artifact with no TSV row (by name or path), and a laptop copy in the
    registry that is a broken link or missing.
    """
    errors, warnings = [], []
    with open(reg_path, encoding="utf-8") as fh:
        arts = json.load(fh).get("artifacts", {})
    root = data_root or repo_root(reg_path)
    ids = {norm(r["dataset_id"].split("/")[-1]) for r in rows}
    tsv_paths = {r["path"].rstrip("/") for r in rows if r["path"].startswith("/")}
    tag = os.path.basename(root)
    unmatched = []
    for key, art in sorted(arts.items()):
        if not isinstance(art, dict) or art.get("status") == "retired":
            continue
        laptop, live = [], []
        for c in art.get("copies") or []:
            if not (isinstance(c, dict) and c.get("host") == "laptop" and isinstance(c.get("path"), str)):
                continue
            # A copy the registry itself marks removed or not usable is history, not a claim.
            claimed = not any(c.get(f) for f in NOT_LIVE) and c.get("status") != "NOT USABLE"
            for one in expand_braces(c["path"]):
                if PLAIN_PATH.match(one):
                    p = (one if one.startswith("/") else os.path.join(root, one)).rstrip("/")
                    laptop.append(p)
                    if claimed:
                        live.append(p)
        if check_fs:
            for p in live:
                if os.path.islink(p) and not os.path.exists(p):
                    errors.append("registry %s %s: laptop copy is a broken link (%s -> %s); it is not a copy"
                                  % (tag, key, os.path.relpath(p, root), os.readlink(p)))
                elif not os.path.lexists(p):
                    warnings.append("registry %s %s: laptop copy listed but missing: %s"
                                    % (tag, key, os.path.relpath(p, root)))
        folder = art.get("folder") if isinstance(art.get("folder"), str) else ""
        candidates = set(laptop) | ({folder.rstrip("/")} if folder.startswith("/") else set())
        if norm(key) not in ids and not candidates & tsv_paths:
            unmatched.append(key)
    if unmatched:
        # One line, so the per-copy errors above stay visible.
        warnings.append("registry %s: %d artifacts have no DATA-LOCATIONS row (by name or path): %s"
                        % (tag, len(unmatched), ", ".join(unmatched)))
    return errors, warnings


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("tsv", nargs="?", default=DEFAULT_TSV)
    ap.add_argument("--today", help="YYYY-MM-DD (default: today)")
    ap.add_argument("--no-fs", action="store_true", help="skip path-exists checks")
    ap.add_argument("--registry", action="append", default=[], metavar="REGISTRY_JSON",
                    help="also cross-check a project registry.json against the TSV (repeatable)")
    ap.add_argument("--data-root", help="checkout that holds the registry's data "
                    "(default: the registry's git checkout, or the main one for a worktree)")
    ap.add_argument("--before-delete", action="append", default=[], metavar="DATASET_ID@LOCATION[#EXACT_PATH]",
                    help="count the verified copies that would remain after deleting these (repeatable)")
    args = ap.parse_args(argv)
    today = parse_date(args.today) if args.today else date.today()
    if os.path.realpath(args.tsv) != os.path.realpath(CANONICAL_TSV):
        # P047 part 2: a stale copy of the register on the drive had the same row count.
        print("ERROR: %s is not the canonical register (%s); refusing to read it"
              % (args.tsv, CANONICAL_TSV))
        return 2
    try:
        with open(args.tsv, newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)
            if reader.fieldnames != COLUMNS:
                print("ERROR: header does not match the README columns: %s" % reader.fieldnames)
                return 2
            rows = [{k: (v or "").strip() for k, v in r.items() if k is not None} for r in reader]
    except OSError as exc:
        print("ERROR: cannot read %s: %s" % (args.tsv, exc))
        return 2
    errors, warnings = check(rows, today, check_fs=not args.no_fs)
    if args.before_delete:
        results = before_delete(rows, args.before_delete, today=today, check_fs=not args.no_fs)
        for _, line in results:
            print(line)
        print("(register: %d errors elsewhere; run without --before-delete to list them)" % len(errors))
        return 0 if all(ok for ok, _ in results) else 1
    for reg in args.registry:
        try:
            e, w = registry_check(reg, rows, check_fs=not args.no_fs, data_root=args.data_root)
        except (OSError, ValueError) as exc:
            print("ERROR: cannot read registry %s: %s" % (reg, exc))
            return 2
        errors += e
        warnings += w
    datasets = len({r["dataset_id"] for r in rows})
    print("%d rows, %d datasets: %d errors, %d warnings" % (len(rows), datasets, len(errors), len(warnings)))
    for e in errors:
        print("ERROR " + e)
    for w in warnings:
        print("WARN  " + w)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
