#!/usr/bin/python3 -IS
"""Seal irreplaceable datasets on the Research drive (storage policy v5, M1; Annex C step 4).

Usage:
  cold_seal.py check LIST         all checks for a seal list, no change (as yourself)
  sudo cold_seal.py seal LIST     checks again, asks for the list digest, then sets schg
  cold_seal.py proven PATH [MANIFEST SHA256]
                                  exit 0 only if PATH is sealed now: a dataset folder on the
                                  checked drive, schg on it and on everything in it. With
                                  MANIFEST (relative to PATH) and SHA256 it also proves the
                                  content: the manifest has that sha256 and every file under
                                  PATH is listed in it and byte-identical (the delete-time proof)
  cold_seal.py unsealed [TSV]     "irreplaceable, not sealed" list with bytes and age;
                                  informational, always exit 0 unless the TSV is unreadable

LIST is a name ([a-z0-9-]+), never a path: the file is
~/agent/notes/storage-policy/seal-lists/LIST.tsv with exactly the columns  (public-text: ok, documented agent hub, AGENTS.md)
  dataset_id  seal_path  manifest  manifest_base  manifest_sha256  closed_by  closed_on
manifest and manifest_base are relative to seal_path. The manifest may sit outside the sealed
folder but inside its dataset folder (datasets/<project>/<name>), e.g. seal data/ with
manifest ../MANIFEST.sha256; every file under seal_path must be listed in it. closed_by/closed_on
record the owning director's confirmation that the dataset is closed. The list digest to type
is its first 16 hex characters (spaces and case ignored).

An entry is refused when: its real path is not a folder at least two levels under
/Volumes/Research/datasets/ on the drive with the expected volume and store UUIDs (a physical,
external, encrypted APFS volume, not a disk image); it is or contains a symlink, a hard-linked
file, a folder that cannot be read, or another mounted file system; a file under it is open for
writing or was changed in the last 24 h; its class is not irreplaceable (D21) or no present
drive row of the dataset lies at, under or directly above it; the manifest's sha256 differs from
the list, from the drive row, or from any other counting row of the dataset, or no other
counting row states one; a manifest file is missing or has other bytes; or the folder holds a
file the manifest lacks (P026). An entry that is already sealed is reported, not re-checked.

After setting the flag, the tool re-verifies the now-frozen folder (every file against the
manifest) before it writes a receipt with sealed=true; a "start" receipt is written first.

What a proof is worth: `proven` reads the flags now; it is a proof only when the human runs the
installed absolute path himself. Output relayed by an agent is not a proof. The register and the
list are written by the same user an agent runs as, so their cross-checks are consistency checks,
not a defence against that agent; pass the content hash from the copy you are about to delete.

There is no flag or environment variable that relaxes a check. Install root-owned and
self-contained (stdlib only); it runs Python isolated (-IS), so no module from a checkout or the
current folder is imported. Under sudo every check runs as the calling user (with that user's
groups); only chflags runs as root. This file prints its own sha256 first; that is advisory only
(a replaced file can print anything): compare `/usr/bin/shasum -a 256` of the installed path.
"""
import csv
import hashlib
import io
import json
import os
import plistlib
import pwd
import re
import signal
import stat
import subprocess
import sys
import time

VOLUME = "/Volumes/Research"
VOLUME_UUID = "A6F9ADD9-3189-41ED-8D98-BC84325C48C0"
STORE_UUID = "8E22084D-5D7A-4DEE-AB7B-8E4D39B7DDC4"   # the APFS physical store (DiskUUID)
DATASETS = VOLUME + "/datasets"
INTERNAL = ("/", "/System/Volumes/Data")
SEAL_FLAG = stat.SF_IMMUTABLE
LIST_COLUMNS = ["dataset_id", "seal_path", "manifest", "manifest_base", "manifest_sha256",
                "closed_by", "closed_on"]
QUIET_SECONDS = 24 * 3600
DIGEST_CHARS = 16
HEX_RUN = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{8,}(?![0-9A-Za-z])")
# the same byte-level check as data_locations_check.BYTE_CHECK (parity is tested)
BYTE_CHECK = re.compile(r"sha\d*sum|shasum|md5|b3sum|rsync\s+[^;]*--checksum|lfs|\bdiff\b|\bcmp\b"
                        r"|t5_bucket_deposit\.py verify\b[^;]*BUCKET VERIFIED"
                        r"|t5_cday_ship\.py\b[^;]*\d+ files sha256 OK manifest [0-9a-f]{8}"
                        r"|verify_public_deposit\.py\b[^;]*?\b(\d+)/\1 verified by sha256(?!, \d+ problem)", re.I)
STRAY_DEPTH = 4   # datasets/<project>/<name>/<sub>/<sub>


class Refused(Exception):
    pass


def safe(s):
    """Text from file names and the register, with control characters made visible."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", lambda m: "\\x%02x" % ord(m.group()), str(s))


# ---------------------------------------------------------------- volume and path

def diskutil_info(what):
    out = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", what],
                         capture_output=True, check=True).stdout
    return plistlib.loads(out)


def check_volume(volume=VOLUME, uuid=VOLUME_UUID, store_uuid=STORE_UUID,
                 info_reader=diskutil_info, internal=INTERNAL, allow_image=False):
    """The volume is mounted, not an internal-disk folder, and is the expected physical drive.

    allow_image exists for the tests (a real attached image); no command line reaches it."""
    if not os.path.isdir(volume):
        raise Refused("%s is not mounted: cannot verify" % volume)
    if not os.path.ismount(volume):
        raise Refused("%s is a plain folder, not a mounted volume" % volume)
    dev = os.stat(volume).st_dev
    for p in internal:
        if os.path.exists(p) and os.stat(p).st_dev == dev:
            raise Refused("%s is on the internal disk (%s)" % (volume, p))
    try:
        info = info_reader(volume)
        if info.get("VolumeUUID") != uuid:
            raise Refused("volume UUID of %s is %r, expected %s"
                          % (volume, info.get("VolumeUUID"), uuid))
        if not allow_image:
            if info.get("BusProtocol") in (None, "Disk Image"):
                raise Refused("%s is a disk image or has no bus (%r)"
                              % (volume, info.get("BusProtocol")))
            if info.get("Internal") is not False or info.get("Encryption") is not True:
                raise Refused("%s is not an external encrypted volume" % volume)
            stores = info.get("APFSPhysicalStores") or []
            if len(stores) != 1:
                raise Refused("%s has %d physical stores, expected 1" % (volume, len(stores)))
            store = info_reader(stores[0].get("APFSPhysicalStore", ""))
            if store.get("DiskUUID") != store_uuid or store.get("BusProtocol") == "Disk Image":
                raise Refused("physical store of %s is %r, expected %s"
                              % (volume, store.get("DiskUUID"), store_uuid))
    except (OSError, ValueError, subprocess.CalledProcessError) as e:
        raise Refused("cannot read the volume information of %s: %s" % (volume, e))
    return dev


VOL_KEYS = ("volume", "uuid", "store_uuid", "info_reader", "internal", "allow_image")


def check_seal_path(path, datasets=DATASETS, **vol):
    """Real path, no symlink anywhere in it, a folder >= 2 levels under datasets/, on the volume.
    Returns (path, (st_dev, st_ino))."""
    dev = check_volume(**vol)
    if not os.path.isabs(path):
        raise Refused("not an absolute path: %s" % path)
    norm = os.path.normpath(path)
    if os.path.realpath(norm) != norm:
        raise Refused("%s is or passes through a symlink (real path %s)"
                      % (path, os.path.realpath(norm)))
    rel = os.path.relpath(norm, datasets)
    parts = rel.split(os.sep)
    if parts[0] in (os.curdir, os.pardir) or len(parts) < 2:
        raise Refused("%s is not a dataset folder under %s/<project>/" % (path, datasets))
    st = os.lstat(norm)
    if not stat.S_ISDIR(st.st_mode):
        raise Refused("%s is not a folder" % path)
    if st.st_dev != dev:
        raise Refused("%s is not on the volume %s" % (path, vol.get("volume", VOLUME)))
    return norm, (st.st_dev, st.st_ino)


def dataset_root(path, datasets=DATASETS):
    """datasets/<project>/<name> for any path at or under it."""
    parts = os.path.relpath(os.path.normpath(path), datasets).split(os.sep)
    return os.path.join(datasets, parts[0], parts[1])


def _raise(e):
    raise e


def walk(top):
    """Every entry under top (not top itself), as (path, lstat). Does not follow symlinks;
    a folder that cannot be read raises OSError instead of being skipped."""
    for d, dirs, files in os.walk(top, followlinks=False, onerror=_raise):
        dirs.sort()
        for n in sorted(dirs) + sorted(files):
            q = os.path.join(d, n)
            yield q, os.lstat(q)


# ---------------------------------------------------------------- the delete-time proof

def seal_proven(path, flag=SEAL_FLAG, datasets=DATASETS, **vol):
    """(True, "") only if path is a dataset folder on the checked volume and it and everything
    in it carry flag. A register value keep_register=sealed is never proof; this reads st_flags
    now. It says nothing about content: see content_proven."""
    try:
        norm, (dev, _) = check_seal_path(path, datasets=datasets, **vol)
    except Refused as e:
        return False, str(e)
    except OSError as e:
        return False, "cannot read: %s" % e
    try:
        if not os.lstat(norm).st_flags & flag:
            return False, "folder carries no seal flag"
        for q, s in walk(norm):
            if s.st_dev != dev:
                return False, "another file system inside: %s" % os.path.relpath(q, norm)
            if not s.st_flags & flag:
                return False, "not sealed: %s" % os.path.relpath(q, norm)
    except OSError as e:
        return False, "cannot read: %s" % e
    return True, ""


def content_proven(path, manifest, manifest_sha256, flag=SEAL_FLAG, datasets=DATASETS, **vol):
    """seal_proven, and the manifest (relative to path) has manifest_sha256 and every file
    under path is listed in it and byte-identical."""
    ok, why = seal_proven(path, flag=flag, datasets=datasets, **vol)
    if not ok:
        return False, why
    norm = os.path.normpath(path)
    entry = {"seal_path": norm, "manifest": manifest, "manifest_base": ".",
             "manifest_sha256": manifest_sha256, "_datasets": datasets}
    try:
        check_contents(entry, writers=None, quiet=False, dev=os.lstat(norm).st_dev)
    except Refused as e:
        return False, str(e)
    except OSError as e:
        return False, "cannot read: %s" % e
    return True, ""


# ---------------------------------------------------------------- register

def parse_tsv(raw, where, columns=None):
    """Rows from TSV bytes. With columns, the header must be exactly columns and no row may
    have extra fields."""
    text = raw.decode("utf-8")
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter="\t",
                            quoting=csv.QUOTE_NONE, restval="")
    rows = list(reader)
    if columns is not None:
        if reader.fieldnames != columns:
            raise Refused("%s: header is not exactly %s" % (where, " ".join(columns)))
        for n, r in enumerate(rows, 2):
            if None in r:
                raise Refused("%s: line %d has extra fields" % (where, n))
    return rows


def read_tsv(path, columns=None):
    with open(path, "rb") as f:
        return parse_tsv(f.read(), path, columns)


def byte_checked(row):
    return bool(row.get("verified_at")) and bool(BYTE_CHECK.search(row.get("verified_how") or ""))


def counting(row):
    """As data_locations_check.counts: present, verified byte-level, and not on Toolforge, which is
    scratch only, never a copy, whatever keep_register says (Lodewijk 2026-12-07, E2775)."""
    if row.get("status") != "present" or not byte_checked(row) or row.get("_gone"):
        return False
    if row.get("location") == "toolforge":
        return False
    return True


def stated_hashes(row):
    hs = [h.lower() for h in HEX_RUN.findall(row.get("sha256_manifest") or "")]
    long = [h for h in hs if len(h) > 64]
    if long:
        raise Refused("unreadable manifest hash on %s %s (%d hex characters)"
                      % (row.get("location"), row.get("path"), len(long[0])))
    return hs


def under(path, top):
    path, top = os.path.normpath(path or ""), os.path.normpath(top or "")
    return path == top or path.startswith(top + os.sep)


SEALABLE = {"irreplaceable", "paper-output"}   # D21, D49-1, D50(b): never unknown or untested data


def check_register(entry, rows, manifest_sha):
    """Class, drive row and the manifest hash against every other counting row of the dataset."""
    ds = [r for r in rows if r.get("dataset_id") == entry["dataset_id"]]
    if not ds:
        raise Refused("no register rows for %s" % entry["dataset_id"])
    classes = {r.get("class") for r in ds}
    if not classes or not classes <= SEALABLE:
        raise Refused("class is %s, not irreplaceable or paper-output only (D21, D49-1)"
                      % ",".join(sorted(str(c) for c in classes)))
    seal = entry["seal_path"]
    drive = [r for r in ds if r.get("location") == "drive" and r.get("status") == "present"
             and (under(r.get("path"), seal)
                  or os.path.dirname(seal) == os.path.normpath(r.get("path") or ""))]
    if not drive:
        raise Refused("no present drive row of %s at, under or directly above %s"
                      % (entry["dataset_id"], seal))
    notes = []
    for r in drive:
        if not under(r.get("path"), seal):
            notes.append("drive row path %s is the folder above the seal; when it is marked "
                         "sealed its path must become %s (the delete-time proof reads the flag "
                         "at the row's path)" % (r.get("path"), seal))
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
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def parse_manifest(raw):
    """{relative path: sha256} from manifest bytes (GNU or BSD lines). Escaped GNU lines
    (leading backslash) and listing a path twice are refused."""
    entries = {}
    text = raw.decode("utf-8", errors="surrogateescape")
    for n, line in enumerate(text.split("\n"), 1):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        if line.startswith("\\"):
            raise Refused("manifest line %d is an escaped GNU line (a name with a backslash or "
                          "newline); not supported" % n)
        gnu = re.match(r"^([0-9a-fA-F]{64}) [ *](.+)$", line)
        bsd = re.match(r"^SHA256 \((.+)\) = ([0-9a-fA-F]{64})$", line)
        if gnu:
            h, p = gnu.groups()
        elif bsd:
            p, h = bsd.groups()
        else:
            raise Refused("manifest line %d is not a sha256 line" % n)
        p = os.path.normpath(p)
        if p.split(os.sep)[0] == os.pardir or os.path.isabs(p):
            raise Refused("manifest line %d points outside its base: %s" % (n, safe(p)))
        if p in entries:
            raise Refused("manifest lists %s twice" % safe(p))
        entries[p] = h.lower()
    if not entries:
        raise Refused("manifest is empty")
    return entries


def _lsof_dev(val):
    try:
        return int(val, 16) if val.startswith("0x") else int(val)
    except ValueError:
        return None


def open_writers(top):
    """Files under top that a process has open for writing (lsof; as the calling user).
    Matches by path and by (device, inode), so a name lsof spells differently still counts.
    An lsof that fails or prints nothing refuses: no answer is not 'no writers'."""
    ids = set()
    for _, s in walk(top):
        if stat.S_ISREG(s.st_mode):
            ids.add((s.st_dev, s.st_ino))
    r = subprocess.run(["/usr/sbin/lsof", "-nP", "-F", "pfaDin"], capture_output=True,
                       text=True, errors="surrogateescape")
    if r.returncode not in (0, 1) or not r.stdout.strip():
        raise Refused("cannot list open files (lsof exit %d)" % r.returncode)
    found, pid, cur = [], None, {}
    for line in r.stdout.splitlines():
        tag, val = line[:1], line[1:]
        if tag == "p":
            pid, cur = val, {}
        elif tag == "f":
            cur = {}
        elif tag in "aDi":
            cur[tag] = val
        elif tag == "n":
            mode = cur.get("a", "")
            if "w" in mode or "u" in mode:
                ino = cur.get("i", "")
                hit = under(val, top) or (ino.isdigit()
                                          and (_lsof_dev(cur.get("D", "")), int(ino)) in ids)
                if hit:
                    found.append("%s (pid %s)" % (val, pid))
            cur = {}
    return found


def check_contents(entry, now=None, writers=open_writers, dev=None, quiet=True):
    """No symlinks, hard links, unreadable folders or nested mounts; quiet for 24 h (quiet=True);
    no open writer (writers not None); every file listed and byte-identical. The manifest is read
    once: the bytes that are hashed are the bytes that are parsed."""
    top = entry["seal_path"]
    now = time.time() if now is None else now
    dev = os.lstat(top).st_dev if dev is None else dev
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
        rel = safe(os.path.relpath(q, top))
        if s.st_dev != dev:
            raise Refused("another file system is mounted inside: %s" % rel)
        if stat.S_ISLNK(s.st_mode):
            raise Refused("contains a symlink: %s" % rel)
        if quiet and now - max(s.st_mtime, s.st_ctime) < QUIET_SECONDS:
            recent.append(rel)
        if stat.S_ISREG(s.st_mode):
            if s.st_nlink != 1:
                raise Refused("hard-linked file (%d links): %s" % (s.st_nlink, rel))
            files.append(q)
        elif not stat.S_ISDIR(s.st_mode):
            raise Refused("not a file or folder: %s" % rel)
    if recent:
        raise Refused("changed in the last 24 h: %s" % ", ".join(recent[:5]))
    if writers is not None:
        w = writers(top)
        if w:
            raise Refused("open for writing: %s" % ", ".join(safe(x) for x in w[:5]))
    fd = os.open(manifest, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        raw = f.read()
    msha = hashlib.sha256(raw).hexdigest()
    if msha != entry["manifest_sha256"].lower():
        raise Refused("manifest sha256 is %s, the list says %s"
                      % (msha[:16], safe(entry["manifest_sha256"][:16])))
    listed = parse_manifest(raw)
    unlisted = [safe(os.path.relpath(q, top)) for q in files
                if q != manifest and os.path.relpath(q, base) not in listed]
    if unlisted:
        raise Refused("%d file(s) not in the manifest: %s" % (len(unlisted), ", ".join(unlisted[:5])))
    nbytes = 0
    for rel, h in sorted(listed.items()):
        q = os.path.join(base, rel)
        if not os.path.isfile(q) or os.path.islink(q):
            raise Refused("listed but missing: %s" % safe(rel))
        if sha256_file(q) != h:
            raise Refused("bytes differ from the manifest: %s" % safe(rel))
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
        v = entry.get(c) or ""
        if v != v.strip():
            raise Refused("column %s has surrounding whitespace" % c)
        if c not in ("manifest_base", "closed_by", "closed_on") and not v:
            raise Refused("column %s is empty" % c)
    vol = {k: kw[k] for k in VOL_KEYS if k in kw}
    datasets = kw.get("datasets", DATASETS)
    norm, ident = check_seal_path(entry["seal_path"], datasets=datasets, **vol)
    entry = dict(entry, _datasets=datasets, seal_path=norm)
    msha, nfiles, nbytes = check_contents(entry, now=kw.get("now"), dev=ident[0],
                                          writers=kw.get("writers", open_writers))
    notes = check_register(entry, rows, msha)
    # checked last, so a check run on a draft list still shows every other reason
    if not (re.fullmatch(r"[A-Z]{2,4}-\d{2}", entry.get("closed_by") or "")
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry.get("closed_on") or "")):
        raise Refused("all other checks pass; the owning director has not confirmed the "
                      "dataset is closed (closed_by, closed_on)")
    return {"dataset_id": entry["dataset_id"], "seal_path": norm,
            "manifest": entry["manifest"], "manifest_base": entry["manifest_base"],
            "manifest_sha256": msha, "files": nfiles, "bytes": nbytes, "notes": notes,
            "dev": ident[0], "ino": ident[1]}


def run_checks(entries, rows, proven=None, **kw):
    """(ok, refused, already): an entry already sealed is reported, not re-checked (its ctime
    moved when it was sealed, so the 24 h rule would refuse it)."""
    proven = proven or (lambda p: seal_proven(
        p, datasets=kw.get("datasets", DATASETS), **{k: kw[k] for k in VOL_KEYS if k in kw}))
    ok, refused, already = [], [], []
    for e in entries:
        try:
            if e.get("seal_path") and proven(e["seal_path"])[0]:
                already.append(e)
                continue
            ok.append(check_entry(e, rows, **kw))
        except Refused as x:
            refused.append((e.get("dataset_id"), e.get("seal_path"), str(x)))
        except (OSError, ValueError) as x:
            refused.append((e.get("dataset_id"), e.get("seal_path"), "cannot read: %s" % x))
    return ok, refused, already


def apply_seal(path, flag=SEAL_FLAG, expect=None):
    """Set flag on path FIRST (so nothing can be renamed in or out of it), then on everything
    under it, top-down, each folder's entries before the folder is entered. Every call names a
    single entry relative to an open folder, so no symlink in a path string is ever resolved.
    expect=(st_dev, st_ino) recorded by the checks: a swapped folder is refused."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    cwd = os.open(".", os.O_RDONLY)
    try:
        st = os.fstat(fd)
        if expect is not None and (st.st_dev, st.st_ino) != tuple(expect):
            raise Refused("%s is not the folder that was checked" % path)
        os.fchdir(fd)
        os.lchflags(".", os.lstat(".").st_flags | flag)
        for _, dirs, files, dfd in os.fwalk(".", dir_fd=fd, follow_symlinks=False,
                                            onerror=_raise):
            os.fchdir(dfd)
            for n in sorted(dirs) + sorted(files):
                s = os.lstat(n)
                if s.st_dev != st.st_dev:
                    raise Refused("another file system inside: %s" % safe(n))
                if stat.S_ISLNK(s.st_mode):
                    raise Refused("symlink appeared: %s" % safe(n))
                if stat.S_ISREG(s.st_mode) and s.st_nlink != 1:
                    raise Refused("hard-linked file: %s" % safe(n))
                os.lchflags(n, s.st_flags | flag)
    finally:
        os.fchdir(cwd)
        os.close(cwd)
        os.close(fd)


def verify_after_seal(r, flag=SEAL_FLAG, datasets=DATASETS, **vol):
    """The frozen folder: proven, and its content is still exactly what was checked."""
    ok, why = seal_proven(r["seal_path"], flag=flag, datasets=datasets, **vol)
    if not ok:
        return False, why
    entry = dict(r, _datasets=datasets)
    try:
        msha, nfiles, nbytes = check_contents(entry, writers=None, quiet=False, dev=r["dev"])
    except Refused as e:
        return False, "content changed before the seal: %s" % e
    except OSError as e:
        return False, "cannot read: %s" % e
    if (msha, nfiles, nbytes) != (r["manifest_sha256"], r["files"], r["bytes"]):
        return False, "content changed before the seal (files or bytes differ)"
    return True, ""


def append_receipt(path, rec):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
        f.flush()
        os.fsync(f.fileno())


def norm_digest(s):
    return re.sub(r"\s+", "", s or "").lower()


def seal_flow(ok, refused, digest, typed, list_name, receipt_path, apply, verify,
              out=print, tool_sha=""):
    """Compare the typed digest, then per entry: start receipt, apply, verify, done receipt.
    Returns 1 if anything was refused or failed, else 0."""
    rc = 1 if refused else 0
    if not ok:
        return rc
    if norm_digest(typed) != digest[:DIGEST_CHARS]:
        out("digest does not match; nothing sealed")
        return 1
    for r in ok:
        base = dict(r, list=list_name, list_digest=digest, volume_uuid=VOLUME_UUID,
                    tool_sha256=tool_sha)
        append_receipt(receipt_path, dict(base, event="start",
                                          time=time.strftime("%Y-%m-%d %H:%M:%S")))
        try:
            apply(r)
            sealed, why = verify(r)
        except (Refused, OSError) as e:
            sealed, why = False, "seal failed: %s" % e
        append_receipt(receipt_path, dict(base, event="done", sealed=sealed, why=why,
                                          time=time.strftime("%Y-%m-%d %H:%M:%S")))
        out("%s %s%s" % ("SEALED " if sealed else "FAILED ", safe(r["seal_path"]),
                         "" if sealed else "\n          %s" % safe(why)))
        rc |= 0 if sealed else 1
    return rc


# ---------------------------------------------------------------- unsealed list

def unsealed(rows, today=None, proven=seal_proven, datasets=DATASETS):
    """(dataset_id, bytes, age_days, why) for every irreplaceable or paper-output dataset with no
    proven seal (D49-1)."""
    today = today or time.strftime("%Y-%m-%d")
    t0 = time.mktime(time.strptime(today, "%Y-%m-%d"))
    by = {}
    for r in rows:
        by.setdefault(r.get("dataset_id"), []).append(r)
    out = []
    for ds, rs in sorted(by.items(), key=lambda kv: str(kv[0])):
        live = [r for r in rs if r.get("status") == "present"]
        if not live or not any(r.get("class") in SEALABLE for r in live):
            continue
        marked = [r for r in live if r.get("location") == "drive"
                  and r.get("keep_register") == "sealed"]
        why = None
        if marked:
            reasons = []
            for r in marked:
                ok, reason = proven((r.get("path") or "").rstrip("/"))
                if ok:
                    reasons = []
                    break
                reasons.append(reason)
            if reasons:
                why = "marked sealed, not proven: %s" % reasons[0]
        else:
            why = ("drive row, not sealed" if any(r.get("location") == "drive" for r in live)
                   else "no drive copy")
        if why is None:
            continue
        nbytes = max((int(r["bytes"]) for r in live
                      if re.fullmatch(r"[0-9]+", r.get("bytes") or "")), default=0)
        dates = []
        for r in live:
            d = r.get("verified_at") or (r.get("updated_at") or "")[:10]
            try:
                dates.append(time.mktime(time.strptime(d, "%Y-%m-%d")))
            except ValueError:
                pass
        age = int((t0 - min(dates)) // 86400) if dates else -1
        out.append((ds, nbytes, age, why))
    return out


def stray_flags(rows, datasets=DATASETS, flag=SEAL_FLAG, depth=STRAY_DEPTH):
    """Folders up to `depth` levels under datasets/ that carry the flag but are not at, under or
    above a sealed drive row (a renamed parent or a cloned copy), and sealed rows whose path is
    gone. A folder that cannot be read is listed as stray: unknown is not clean."""
    sealed_paths = {os.path.normpath(r["path"]) for r in rows if r.get("location") == "drive"
                    and r.get("keep_register") == "sealed" and r.get("status") == "present"
                    and r.get("path")}
    gone = sorted(p for p in sealed_paths if not os.path.lexists(p))
    stray = []

    def visit(d, level):
        try:
            names = sorted(os.listdir(d))
        except OSError as e:
            stray.append("%s (cannot read: %s)" % (d, e.strerror))
            return
        for name in names:
            q = os.path.join(d, name)
            try:
                s = os.lstat(q)
            except OSError:
                continue
            if not stat.S_ISDIR(s.st_mode):
                continue
            related = any(under(p, q) or under(q, p) for p in sealed_paths)
            if level >= 2 and s.st_flags & flag and not related:
                stray.append(q)
                continue
            if level < depth and not any(under(q, p) for p in sealed_paths):
                visit(q, level + 1)

    if os.path.isdir(datasets):
        visit(datasets, 1)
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


def drop_to_user(uid, gid):
    """euid/egid and the supplementary groups of the calling user; the real uid stays 0 so
    seteuid(0) can return for chflags only."""
    name = pwd.getpwuid(uid).pw_name
    os.setgroups(os.getgrouplist(name, gid)[:16])
    os.setegid(gid)
    os.seteuid(uid)


def load_list(name, home):
    """(path, digest, entries), all from one read of the file."""
    p = seal_list_path(name, home)
    with open(p, "rb") as f:
        raw = f.read()
    return p, hashlib.sha256(raw).hexdigest(), parse_tsv(raw, p, LIST_COLUMNS)


def register_path(home):
    return os.path.join(home, "agent", "notes", "data-locations", "DATA-LOCATIONS.tsv")


def report(ok, refused, already=(), out=print):
    for r in already:
        out("SEALED  %-40s %s (already; not re-checked)" % (safe(r.get("dataset_id")),
                                                           safe(r.get("seal_path"))))
    for r in ok:
        out("OK      %-40s %d files, %d bytes, manifest %s\n          %s" % (
            safe(r["dataset_id"]), r["files"], r["bytes"], r["manifest_sha256"][:16],
            safe(r["seal_path"])))
        for n in r["notes"]:
            out("          note: %s" % safe(n))
    for ds, path, why in refused:
        out("REFUSED %-40s %s\n          %s" % (safe(ds), safe(path), safe(why)))


def grouped(digest):
    d = digest[:DIGEST_CHARS]
    return " ".join(d[i:i + 4] for i in range(0, len(d), 4))


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 2
    print("cold_seal.py sha256 %s (advisory; compare /usr/bin/shasum)" % self_digest())
    cmd, args = argv[0], argv[1:]
    try:
        uid, gid = user_ids()
        home = pwd.getpwuid(uid).pw_dir
        if cmd != "seal" and os.geteuid() == 0:
            raise Refused("only seal runs under sudo; run %s as yourself" % cmd)
        if cmd == "proven" and len(args) in (1, 3):
            if len(args) == 1:
                ok, why = seal_proven(args[0])
            else:
                ok, why = content_proven(args[0], args[1], args[2])
            print("SEALED%s" % (" (content verified)" if ok and len(args) == 3 else "")
                  if ok else "NOT SEALED: %s" % safe(why))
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
                print("  %-44s %14d B  %4s d  %s" % (safe(ds), nbytes,
                                                     age if age >= 0 else "?", safe(why)))
            if mounted:
                gone, stray = stray_flags(rows)
                for p in gone:
                    print("  sealed row, path gone: %s" % safe(p))
                for p in stray:
                    print("  flagged folder with no sealed row: %s" % safe(p))
            return 0
        if cmd in ("check", "seal") and len(args) == 1:
            if cmd == "seal" and os.geteuid() != 0:
                raise Refused("seal needs sudo; use check to test a list")
            if os.geteuid() == 0:  # every check runs as the calling user
                drop_to_user(uid, gid)
            lp, digest, entries = load_list(args[0], home)
            if not entries:
                raise Refused("the list %s has no entries" % args[0])
            rows = read_tsv(register_path(home))
            print("list %s  digest %s  %d entr%s" % (lp, grouped(digest), len(entries),
                                                     "y" if len(entries) == 1 else "ies"))
            ok, refused, already = run_checks(entries, rows)
            report(ok, refused, already)
            if cmd == "check":
                return 1 if refused else 0
            if refused and ok:
                print("Refused entries are skipped; the others can be sealed.")

            if not ok:
                return 1 if refused else 0
            with open("/dev/tty", encoding="utf-8") as tty:
                print("Type the list digest (%d hex characters, as on the card) to seal "
                      "%d dataset(s): " % (DIGEST_CHARS, len(ok)), end="", flush=True)
                typed = tty.readline()

            def apply(r):
                os.seteuid(0)
                try:
                    apply_seal(r["seal_path"], expect=(r["dev"], r["ino"]))
                finally:
                    os.seteuid(uid)

            # no signal can leave a half-flagged tree without its receipts
            blocked = {signal.SIGINT, signal.SIGHUP, signal.SIGTERM, signal.SIGTSTP,
                       signal.SIGQUIT}
            old = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
            try:
                return seal_flow(ok, refused, digest, typed, args[0],
                                 os.path.join(os.path.dirname(lp), "seal-receipts.jsonl"),
                                 apply, verify_after_seal,
                                 tool_sha=self_digest())
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, old)
    except Refused as e:
        print("cold_seal: %s" % safe(e), file=sys.stderr)
        return 2
    except (OSError, ValueError, csv.Error) as e:
        print("cold_seal: %s" % safe(e), file=sys.stderr)
        return 2
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
