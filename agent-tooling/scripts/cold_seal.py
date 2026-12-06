#!/usr/bin/python3 -I
"""Seal irreplaceable datasets on the Research drive (storage policy v5, M1; Annex C step 4).

Usage:
  cold_seal.py check LIST         all checks for a seal list, no change (any user)
  sudo cold_seal.py seal LIST     checks again, asks for the list digest, then sets schg
  cold_seal.py proven PATH        exit 0 only if PATH is sealed now: right volume, schg on
                                  the folder and on everything in it (the delete-time proof)
  cold_seal.py unsealed [TSV]     "irreplaceable, not sealed" list with bytes and age;
                                  informational, always exit 0 unless the TSV is unreadable

LIST is a name ([a-z0-9-]+), never a path: the file is
~/agent/notes/storage-policy/seal-lists/LIST.tsv with the columns  (public-text: ok, documented agent hub, AGENTS.md)
  dataset_id  seal_path  manifest  manifest_base  manifest_sha256  closed_by  closed_on
manifest and manifest_base are relative to seal_path. The manifest may sit outside the sealed
folder but inside its dataset folder (datasets/<project>/<name>), e.g. seal data/ with
manifest ../MANIFEST.sha256; every file under seal_path must be listed in it. closed_by/closed_on
record the owning director's confirmation that the dataset is closed.

An entry is refused when: its real path is not a folder at least two levels under
/Volumes/Research/datasets/ on the volume with the expected UUID; it is or contains a symlink;
a file under it is open for writing or was changed in the last 24 h; its class is not
irreplaceable (D21) or no present drive row of the dataset lies at or under it; the manifest's
sha256 differs from the list, from the drive row, or from any other counting row of the dataset,
or no other counting row states one; a manifest file is missing or has other bytes; or the
folder holds a file the manifest lacks (P026).

There is no flag or environment variable that relaxes a check. Install root-owned and
self-contained (stdlib only); it runs Python isolated (-I), so no module from a checkout or the
current folder is imported. Under sudo every check runs as the calling user; only chflags runs
as root. This file prints its own sha256 first, to compare with the reviewed commit.
"""
import csv
import hashlib
import json
import os
import plistlib
import pwd
import re
import stat
import subprocess
import sys
import time

VOLUME = "/Volumes/Research"
VOLUME_UUID = "A6F9ADD9-3189-41ED-8D98-BC84325C48C0"
DATASETS = VOLUME + "/datasets"
INTERNAL = ("/", "/System/Volumes/Data")
SEAL_FLAG = stat.SF_IMMUTABLE
LIST_COLUMNS = ["dataset_id", "seal_path", "manifest", "manifest_base", "manifest_sha256",
                "closed_by", "closed_on"]
QUIET_SECONDS = 24 * 3600
HEX_RUN = re.compile(r"[0-9a-fA-F]{8,64}")


class Refused(Exception):
    pass


# ---------------------------------------------------------------- volume and path

def diskutil_uuid(path):
    out = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", path],
                         capture_output=True, check=True).stdout
    return plistlib.loads(out).get("VolumeUUID")


def check_volume(volume=VOLUME, uuid=VOLUME_UUID, uuid_reader=diskutil_uuid, internal=INTERNAL):
    """The volume is mounted, is not an internal-disk folder, and carries the expected UUID."""
    if not os.path.isdir(volume):
        raise Refused("%s is not mounted: cannot verify" % volume)
    if not os.path.ismount(volume):
        raise Refused("%s is a plain folder, not a mounted volume" % volume)
    dev = os.stat(volume).st_dev
    for p in internal:
        if os.path.exists(p) and os.stat(p).st_dev == dev:
            raise Refused("%s is on the internal disk (%s)" % (volume, p))
    try:
        got = uuid_reader(volume)
    except (OSError, subprocess.CalledProcessError) as e:
        raise Refused("cannot read the volume UUID of %s: %s" % (volume, e))
    if got != uuid:
        raise Refused("volume UUID of %s is %r, expected %s" % (volume, got, uuid))
    return dev


def check_seal_path(path, datasets=DATASETS, **vol):
    """Real path, no symlink anywhere in it, a folder >= 2 levels under datasets/, on the volume."""
    dev = check_volume(**vol)
    if not os.path.isabs(path):
        raise Refused("not an absolute path: %s" % path)
    norm = os.path.normpath(path)
    if os.path.realpath(norm) != norm:
        raise Refused("%s is or passes through a symlink (real path %s)"
                      % (path, os.path.realpath(norm)))
    rel = os.path.relpath(norm, datasets)
    if rel.startswith("..") or rel == "." or len(rel.split(os.sep)) < 2:
        raise Refused("%s is not a dataset folder under %s/<project>/" % (path, datasets))
    st = os.lstat(norm)
    if not stat.S_ISDIR(st.st_mode):
        raise Refused("%s is not a folder" % path)
    if st.st_dev != dev:
        raise Refused("%s is not on the volume %s" % (path, vol.get("volume", VOLUME)))
    return norm


def dataset_root(path, datasets=DATASETS):
    """datasets/<project>/<name> for any path at or under it."""
    parts = os.path.relpath(os.path.normpath(path), datasets).split(os.sep)
    return os.path.join(datasets, parts[0], parts[1])


def walk(top):
    """Every entry under top (not top itself), as (path, lstat). Does not follow symlinks."""
    for d, dirs, files in os.walk(top, followlinks=False):
        dirs.sort()
        for n in sorted(dirs) + sorted(files):
            q = os.path.join(d, n)
            yield q, os.lstat(q)


# ---------------------------------------------------------------- the delete-time proof

def seal_proven(path, flag=SEAL_FLAG, **vol):
    """(True, "") only if path is on the checked volume and it and everything in it carry flag.

    A register value keep_register=sealed is never proof; this reads st_flags now."""
    try:
        check_volume(**vol)
    except Refused as e:
        return False, str(e)
    norm = os.path.normpath(path)
    if not os.path.lexists(norm):
        return False, "path does not exist"
    if os.path.realpath(norm) != norm:
        return False, "path is or passes through a symlink"
    st = os.lstat(norm)
    if st.st_dev != os.stat(vol.get("volume", VOLUME)).st_dev:
        return False, "path is not on the volume"
    if not st.st_flags & flag:
        return False, "folder carries no seal flag"
    for q, s in walk(norm):
        if not s.st_flags & flag:
            return False, "not sealed: %s" % os.path.relpath(q, norm)
    return True, ""


# ---------------------------------------------------------------- register

def read_tsv(path, columns=None):
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE))
    if columns and rows and list(rows[0].keys())[:len(columns)] != columns:
        raise Refused("%s: header is not %s" % (path, "\t".join(columns)))
    return rows


def counting(row):
    return row.get("status") == "present" and bool(row.get("verified_at"))


def stated_hashes(row):
    return [h.lower() for h in HEX_RUN.findall(row.get("sha256_manifest", ""))]


def under(path, top):
    path, top = os.path.normpath(path), os.path.normpath(top)
    return path == top or path.startswith(top + os.sep)


def check_register(entry, rows, manifest_sha):
    """Class, drive row and the manifest hash against every other counting row of the dataset."""
    ds = [r for r in rows if r.get("dataset_id") == entry["dataset_id"]]
    if not ds:
        raise Refused("no register rows for %s" % entry["dataset_id"])
    classes = {r.get("class") for r in ds}
    if classes != {"irreplaceable"}:
        raise Refused("class is %s, not irreplaceable only (D21)" % ",".join(sorted(classes)))
    seal = entry["seal_path"]
    drive = [r for r in ds if r.get("location") == "drive" and r.get("status") == "present"
             and (under(r.get("path", ""), seal)
                  or os.path.dirname(seal) == os.path.normpath(r.get("path", "")))]
    if not drive:
        raise Refused("no present drive row of %s at, under or directly above %s"
                      % (entry["dataset_id"], seal))
    notes = []
    for r in drive:
        if not under(r["path"], seal):
            notes.append("drive row path %s is the folder above the seal; when it is marked "
                         "sealed its path must become %s (the delete-time proof reads the flag "
                         "at the row's path)" % (r["path"], seal))
    for r in drive:
        for h in stated_hashes(r):
            if not manifest_sha.startswith(h):
                raise Refused("drive row states manifest hash %s, the manifest is %s"
                              % (h[:16], manifest_sha[:16]))
    others = [r for r in ds if counting(r) and r not in drive]
    matched = 0
    for r in others:
        hs = stated_hashes(r)
        where = "%s %s" % (r.get("location"), r.get("path"))
        if not hs:
            notes.append("no manifest hash stated on %s" % where)
            continue
        if any(not manifest_sha.startswith(h) for h in hs):
            raise Refused("manifest hash differs from the row at %s (%s vs %s)"
                          % (where, ",".join(h[:16] for h in hs), manifest_sha[:16]))
        matched += 1
    if not matched:
        raise Refused("no other counting row of %s states a manifest hash to compare with"
                      % entry["dataset_id"])
    return notes


# ---------------------------------------------------------------- folder contents

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def parse_manifest(path):
    entries = {}
    with open(path, encoding="utf-8", errors="surrogateescape") as f:
        for n, line in enumerate(f, 1):
            line = line.rstrip("\n")
            if not line.strip():
                continue
            gnu = re.match(r"^([0-9a-fA-F]{64}) [ *](.+)$", line)
            bsd = re.match(r"^SHA256 \((.+)\) = ([0-9a-fA-F]{64})$", line)
            if gnu:
                h, p = gnu.groups()
            elif bsd:
                p, h = bsd.groups()
            else:
                raise Refused("manifest line %d is not a sha256 line" % n)
            p = os.path.normpath(p)
            if p.startswith("..") or os.path.isabs(p):
                raise Refused("manifest line %d points outside its base: %s" % (n, p))
            entries[p] = h.lower()
    if not entries:
        raise Refused("manifest is empty")
    return entries


def open_writers(top):
    """Files under top that a process has open for writing (lsof; as the calling user)."""
    r = subprocess.run(["/usr/sbin/lsof", "-nP", "-F", "pan"], capture_output=True, text=True,
                       errors="surrogateescape")
    found, pid, mode = [], None, ""
    for line in r.stdout.splitlines():
        tag, val = line[:1], line[1:]
        if tag == "p":
            pid = val
        elif tag == "a":
            mode = val
        elif tag == "n":
            if under(val, top) and ("w" in mode or "u" in mode):
                found.append("%s (pid %s)" % (val, pid))
            mode = ""
    return found


def check_contents(entry, now=None, writers=open_writers):
    """No symlinks, quiet for 24 h, no open writer, every file listed and byte-identical."""
    top = entry["seal_path"]
    now = time.time() if now is None else now
    manifest = os.path.normpath(os.path.join(top, entry["manifest"]))
    base = os.path.normpath(os.path.join(top, entry["manifest_base"] or "."))
    ds_root = dataset_root(top, entry.get("_datasets", DATASETS))
    if not under(manifest, ds_root) or os.path.realpath(manifest) != manifest:
        raise Refused("manifest is outside the dataset folder %s or a symlink: %s"
                      % (ds_root, manifest))
    if not under(base, top) or os.path.realpath(base) != base:
        raise Refused("manifest base is outside the sealed folder or a symlink: %s" % base)
    recent, files = [], []
    for q, s in walk(top):
        if stat.S_ISLNK(s.st_mode):
            raise Refused("contains a symlink: %s" % os.path.relpath(q, top))
        if now - max(s.st_mtime, s.st_ctime) < QUIET_SECONDS:
            recent.append(os.path.relpath(q, top))
        if stat.S_ISREG(s.st_mode):
            files.append(q)
        elif not stat.S_ISDIR(s.st_mode):
            raise Refused("not a file or folder: %s" % os.path.relpath(q, top))
    if recent:
        raise Refused("changed in the last 24 h: %s" % ", ".join(recent[:5]))
    w = writers(top)
    if w:
        raise Refused("open for writing: %s" % ", ".join(w[:5]))
    msha = sha256_file(manifest)
    if msha != entry["manifest_sha256"].lower():
        raise Refused("manifest sha256 is %s, the list says %s"
                      % (msha[:16], entry["manifest_sha256"][:16]))
    listed = parse_manifest(manifest)
    unlisted = [os.path.relpath(q, top) for q in files
                if q != manifest and os.path.relpath(q, base) not in listed]
    if unlisted:
        raise Refused("%d file(s) not in the manifest: %s" % (len(unlisted), ", ".join(unlisted[:5])))
    nbytes = 0
    for rel, h in sorted(listed.items()):
        q = os.path.join(base, rel)
        if not os.path.isfile(q) or os.path.islink(q):
            raise Refused("listed but missing: %s" % rel)
        if sha256_file(q) != h:
            raise Refused("bytes differ from the manifest: %s" % rel)
        nbytes += os.lstat(q).st_size
    return msha, len(listed), nbytes


# ---------------------------------------------------------------- the list

def seal_list_path(name, home):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", name or ""):
        raise Refused("a list name is [a-z0-9-]+, not a path: %r" % name)
    return os.path.join(home, "agent", "notes", "storage-policy", "seal-lists", name + ".tsv")


def check_entry(entry, rows, **kw):
    """All checks for one seal-list entry; returns a result dict or raises Refused."""
    for c in LIST_COLUMNS:
        if c not in ("manifest_base", "closed_by", "closed_on") and not (entry.get(c) or "").strip():
            raise Refused("column %s is empty" % c)
    vol = {k: kw[k] for k in ("volume", "uuid", "uuid_reader", "internal") if k in kw}
    datasets = kw.get("datasets", DATASETS)
    entry = dict(entry, _datasets=datasets,
                 seal_path=check_seal_path(entry["seal_path"], datasets=datasets, **vol))
    msha, nfiles, nbytes = check_contents(entry, now=kw.get("now"),
                                          writers=kw.get("writers", open_writers))
    notes = check_register(entry, rows, msha)
    # checked last, so a check run on a draft list still shows every other reason
    if not (re.fullmatch(r"[A-Z]{2,4}-\d{2}", entry.get("closed_by") or "")
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry.get("closed_on") or "")):
        raise Refused("all other checks pass; the owning director has not confirmed the "
                      "dataset is closed (closed_by, closed_on)")
    return {"dataset_id": entry["dataset_id"], "seal_path": entry["seal_path"],
            "manifest_sha256": msha, "files": nfiles, "bytes": nbytes, "notes": notes}


def run_checks(entries, rows, **kw):
    ok, refused = [], []
    for e in entries:
        try:
            ok.append(check_entry(e, rows, **kw))
        except Refused as x:
            refused.append((e.get("dataset_id"), e.get("seal_path"), str(x)))
        except OSError as x:
            refused.append((e.get("dataset_id"), e.get("seal_path"), "cannot read: %s" % x))
    return ok, refused


def apply_seal(path, flag=SEAL_FLAG):
    """Set flag on everything under path, then on path itself. Never follows a symlink."""
    for q, s in walk(path):
        os.lchflags(q, s.st_flags | flag)
    os.lchflags(path, os.lstat(path).st_flags | flag)


# ---------------------------------------------------------------- unsealed list

def unsealed(rows, today=None, proven=seal_proven, datasets=DATASETS):
    """(dataset_id, bytes, age_days, why) for every irreplaceable dataset with no proven seal."""
    today = today or time.strftime("%Y-%m-%d")
    t0 = time.mktime(time.strptime(today, "%Y-%m-%d"))
    by = {}
    for r in rows:
        by.setdefault(r.get("dataset_id"), []).append(r)
    out = []
    for ds, rs in sorted(by.items()):
        live = [r for r in rs if r.get("status") == "present"]
        if not live or not any(r.get("class") == "irreplaceable" for r in live):
            continue
        marked = [r for r in live if r.get("location") == "drive"
                  and r.get("keep_register") == "sealed"]
        why = None
        for r in marked:
            ok, reason = proven(r["path"].rstrip("/"))
            if ok:
                break
            why = "marked sealed, not proven: %s" % reason
        else:
            if not marked:
                why = ("drive row, not sealed" if any(r.get("location") == "drive" for r in live)
                       else "no drive copy")
        if why is None:
            continue
        nbytes = max((int(r["bytes"]) for r in live if r.get("bytes", "").isdigit()), default=0)
        dates = [r.get("verified_at") or r.get("updated_at", "")[:10] for r in live]
        dates = [d for d in dates if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d or "")]
        age = int((t0 - time.mktime(time.strptime(min(dates), "%Y-%m-%d"))) // 86400) if dates else -1
        out.append((ds, nbytes, age, why))
    return out


def stray_flags(rows, datasets=DATASETS, flag=SEAL_FLAG):
    """Folders two levels under datasets/ that carry the flag but match no sealed drive row
    (a renamed parent or a cloned copy), and sealed rows whose path is gone."""
    sealed_paths = {os.path.normpath(r["path"]) for r in rows if r.get("location") == "drive"
                    and r.get("keep_register") == "sealed" and r.get("status") == "present"}
    gone = sorted(p for p in sealed_paths if not os.path.lexists(p))
    stray = []
    if os.path.isdir(datasets):
        for proj in sorted(os.listdir(datasets)):
            pd = os.path.join(datasets, proj)
            if not os.path.isdir(pd) or os.path.islink(pd):
                continue
            for name in sorted(os.listdir(pd)):
                q = os.path.join(pd, name)
                if (os.lstat(q).st_flags & flag
                        and not any(under(p, q) or under(q, p) for p in sealed_paths)):
                    stray.append(q)
    return gone, stray


# ---------------------------------------------------------------- main

def self_digest():
    return sha256_file(os.path.realpath(__file__))


def user_ids():
    if os.geteuid() == 0:
        uid = int(os.environ.get("SUDO_UID", "-1"))
        if uid <= 0:
            raise Refused("run with sudo from your own account, not as root directly")
        return uid, int(os.environ.get("SUDO_GID", "20"))
    return os.getuid(), os.getgid()


def load_list(name, home):
    p = seal_list_path(name, home)
    with open(p, "rb") as f:
        raw = f.read()
    return p, hashlib.sha256(raw).hexdigest(), read_tsv(p, LIST_COLUMNS)


def register_path(home):
    return os.path.join(home, "agent", "notes", "data-locations", "DATA-LOCATIONS.tsv")


def report(ok, refused):
    for r in ok:
        print("OK      %-40s %d files, %d bytes, manifest %s" % (
            r["dataset_id"], r["files"], r["bytes"], r["manifest_sha256"][:16]))
        for n in r["notes"]:
            print("          note: %s" % n)
    for ds, path, why in refused:
        print("REFUSED %-40s %s\n          %s" % (ds, path, why))


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 2
    print("cold_seal.py sha256 %s" % self_digest())
    cmd, args = argv[0], argv[1:]
    try:
        uid, gid = user_ids()
        home = pwd.getpwuid(uid).pw_dir
        if cmd == "proven" and len(args) == 1:
            ok, why = seal_proven(args[0])
            print("SEALED" if ok else "NOT SEALED: %s" % why)
            return 0 if ok else 1
        if cmd == "unsealed" and len(args) <= 1:
            rows = read_tsv(args[0] if args else register_path(home))
            try:
                check_volume()
                mounted = True
            except Refused as e:
                mounted = False
                print("note: %s; every seal reads as not proven" % e)
            items = unsealed(rows)
            print("irreplaceable, not sealed: %d dataset(s), %d bytes" % (
                len(items), sum(i[1] for i in items)))
            for ds, nbytes, age, why in sorted(items, key=lambda i: -i[2]):
                print("  %-44s %14d B  %4s d  %s" % (ds, nbytes, age if age >= 0 else "?", why))
            if mounted:
                gone, stray = stray_flags(rows)
                for p in gone:
                    print("  sealed row, path gone: %s" % p)
                for p in stray:
                    print("  flagged folder with no sealed row: %s" % p)
            return 0
        if cmd in ("check", "seal") and len(args) == 1:
            if cmd == "seal" and os.geteuid() != 0:
                raise Refused("seal needs sudo; use check to test a list")
            if cmd == "check" and os.geteuid() == 0:
                raise Refused("run check as yourself, not under sudo")
            if os.geteuid() == 0:  # every check runs as the calling user
                os.setegid(gid)
                os.seteuid(uid)
            lp, digest, entries = load_list(args[0], home)
            rows = read_tsv(register_path(home))
            print("list %s  digest %s  %d entr%s" % (lp, digest[:8], len(entries),
                                                     "y" if len(entries) == 1 else "ies"))
            ok, refused = run_checks(entries, rows)
            report(ok, refused)
            if cmd == "check" or not ok:
                return 0 if not refused else 1
            if refused:
                print("Refused entries are skipped; the others can be sealed.")
            todo = []
            for r in ok:
                done, _ = seal_proven(r["seal_path"])
                (print("already sealed: %s" % r["seal_path"]) if done else todo.append(r))
            if not todo:
                return 0
            with open("/dev/tty") as tty:
                print("Type the list digest (8 characters, as on the card) to seal %d dataset(s): "
                      % len(todo), end="", flush=True)
                typed = tty.readline().strip()
            if typed != digest[:8]:
                print("digest does not match; nothing sealed")
                return 1
            rc = 0
            for r in todo:
                os.seteuid(0)
                try:
                    apply_seal(r["seal_path"])
                finally:
                    os.seteuid(uid)
                proven_ok, why = seal_proven(r["seal_path"])
                rc |= 0 if proven_ok else 1
                receipt = dict(r, list=args[0], list_digest=digest, volume_uuid=VOLUME_UUID,
                               sealed=proven_ok, why=why, tool_sha256=self_digest(),
                               time=time.strftime("%Y-%m-%d %H:%M:%S"))
                with open(os.path.join(os.path.dirname(lp), "seal-receipts.jsonl"), "a") as f:
                    f.write(json.dumps(receipt) + "\n")
                print("%s %s" % ("SEALED " if proven_ok else "FAILED ", r["seal_path"]))
            return rc
    except Refused as e:
        print("cold_seal: %s" % e, file=sys.stderr)
        return 2
    except OSError as e:
        print("cold_seal: %s" % e, file=sys.stderr)
        return 2
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
