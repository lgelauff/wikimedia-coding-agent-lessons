#!/usr/bin/python3 -I
"""Seal and flag feasibility probe (storage policy v5, Annex C step 2).

Usage: seal_probe.py setup              create the empty test tree on the Research drive
       seal_probe.py flag-uchg          set uchg (as the normal user) on the uchg test folder
       seal_probe.py check KIND LABEL   run the unprivileged probes; KIND = schg | uchg
       seal_probe.py copies KIND        cp -p / ditto / rsync -a of a flagged file: does the flag travel?
       seal_probe.py erase-image        erase as normal user, on a throwaway disk image ONLY
       seal_probe.py status             print the flags of every path in the test tree

It touches nothing outside ROOT (and, for erase-image and the cross-device mv probe, its own
scratch folder). Every write path is checked against those roots before use, and every run first
checks the Research volume UUID and that ROOT is on that device, not on the internal disk.
Results are appended as JSON lines to RESULTS. Stdlib only, /usr/bin/python3.
"""
import hashlib
import json
import os
import plistlib
import stat
import subprocess
import sys
import time

VOLUME = "/Volumes/Research"
VOLUME_UUID = "A6F9ADD9-3189-41ED-8D98-BC84325C48C0"
ROOT = VOLUME + "/seal-test-2026-12-06"
SCRATCH = os.path.expanduser("~/agent/notes/storage-policy/seal-test-scratch")  # public-text: ok, documented agent hub (AGENTS.md)
RESULTS = os.path.expanduser("~/agent/notes/storage-policy/seal-test-results.jsonl")  # public-text: ok, documented agent hub (AGENTS.md)
FLAG = {"schg": stat.SF_IMMUTABLE, "uchg": stat.UF_IMMUTABLE}


def die(msg, code=2):
    print("seal_probe: " + msg, file=sys.stderr)
    sys.exit(code)


def check_volume():
    try:
        out = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", VOLUME],
                             capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        die("cannot read volume info for %s: %s" % (VOLUME, e))
    info = plistlib.loads(out)
    if info.get("VolumeUUID") != VOLUME_UUID:
        die("volume UUID is %r, expected %s" % (info.get("VolumeUUID"), VOLUME_UUID))
    if os.stat(VOLUME).st_dev == os.stat("/").st_dev:
        die("%s is on the internal disk" % VOLUME)
    if os.path.exists(ROOT) and os.stat(ROOT).st_dev != os.stat(VOLUME).st_dev:
        die("%s is not on the Research volume" % ROOT)


def inside(path, *roots):
    real = os.path.realpath(path)
    for r in roots:
        r = os.path.realpath(r)
        if real == r or real.startswith(r + os.sep):
            return True
    return False


def guard(path, *roots):
    if not inside(path, *(roots or (ROOT,))):
        die("refusing path outside the test root: %s" % path)
    return path


def tree(kind):
    g = os.path.join(ROOT, kind)
    p = os.path.join(g, "parent")
    s = os.path.join(p, "sealed")
    return g, p, s


def snapshot(top):
    """Names, sizes, hashes and flags of everything under top; the seal holds if this is unchanged."""
    out = {}
    for d, dirs, files in os.walk(top):
        dirs.sort()
        for n in sorted(dirs + files):
            q = os.path.join(d, n)
            st = os.lstat(q)
            h = None
            if stat.S_ISREG(st.st_mode):
                with open(q, "rb") as f:
                    h = hashlib.sha256(f.read()).hexdigest()
            out[os.path.relpath(q, top)] = (st.st_size, h, st.st_flags)
    return out


def record(row):
    os.makedirs(os.path.dirname(RESULTS), exist_ok=True)
    with open(RESULTS, "a") as f:
        f.write(json.dumps(row) + "\n")


def run(argv):
    r = subprocess.run(argv, capture_output=True, text=True)
    return r.returncode, (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]


def py(fn):
    try:
        fn()
        return 0, [""]
    except OSError as e:
        return e.errno or 1, [str(e)]


def cmd_setup():
    if os.path.exists(ROOT):
        die("%s exists already; not touching it" % ROOT)
    for kind in FLAG:
        g, p, s = tree(kind)
        os.makedirs(os.path.join(s, "sub"))
        for rel, text in (("a.txt", "alpha\n"), ("sub/b.txt", "beta\n")):
            with open(os.path.join(s, rel), "w") as f:
                f.write(text)
        with open(os.path.join(p, "sibling-keep.txt"), "w") as f:
            f.write("sibling\n")
    with open(os.path.join(ROOT, "README.txt"), "w") as f:
        f.write("Seal feasibility test, storage policy v5 Annex C step 2. Test files only. Safe to delete "
                "once unsealed (sudo chflags -R noschg).\n")
    print("created", ROOT)


def cmd_flag_uchg():
    g, p, s = tree("uchg")
    rc, msg = run(["/usr/bin/chflags", "-R", "uchg", guard(s)])
    print("chflags -R uchg:", rc, msg[0])
    sys.exit(rc)


def cmd_check(kind, label):
    if kind not in FLAG:
        die("KIND must be schg or uchg")
    g, p, s = tree(kind)
    for x in (s, os.path.join(s, "a.txt"), os.path.join(s, "sub")):
        if not os.lstat(x).st_flags & FLAG[kind]:
            die("%s does not carry %s; seal it first" % (x, kind))
    if not os.path.exists(os.path.join(p, "sibling-keep.txt")):
        with open(guard(os.path.join(p, "sibling-keep.txt")), "w") as f:
            f.write("sibling\n")
    before = snapshot(s)
    a = os.path.join(s, "a.txt")
    os.makedirs(SCRATCH, exist_ok=True)
    xdev = os.path.join(SCRATCH, "xdev-%s-%d" % (kind, int(time.time())))
    empty = os.path.join(SCRATCH, "empty")
    os.makedirs(empty, exist_ok=True)

    def overwrite():
        with open(a, "w") as f:
            f.write("x")

    def append():
        with open(a, "a") as f:
            f.write("x")

    def newfile(path):
        def f():
            with open(guard(path), "x") as h:
                h.write("x")
        return f

    # (name, expectation, action). expectation: "fail" = must be refused, "ok" = must work.
    probes = [
        ("rm file", "fail", lambda: run(["/bin/rm", "-f", a])),
        ("rm -rf sealed folder", "fail", lambda: run(["/bin/rm", "-rf", s])),
        ("mv sealed folder (same parent)", "fail",
         lambda: run(["/bin/mv", s, guard(os.path.join(p, "sealed-moved"))])),
        ("mv file out", "fail", lambda: run(["/bin/mv", a, guard(os.path.join(p, "a-moved"))])),
        ("mv sealed folder to internal disk", "fail", lambda: run(["/bin/mv", s, xdev])),
        ("overwrite (open w)", "fail", lambda: py(overwrite)),
        ("append (open a)", "fail", lambda: py(append)),
        ("truncate", "fail", lambda: py(lambda: os.truncate(a, 0))),
        ("cp over file", "fail",
         lambda: run(["/bin/cp", os.path.join(p, "sibling-keep.txt"), a])),
        ("new file in sealed folder", "fail", lambda: py(newfile(os.path.join(s, "new.txt")))),
        ("new file in sealed subfolder", "fail",
         lambda: py(newfile(os.path.join(s, "sub", "new.txt")))),
        ("mkdir in sealed folder", "fail", lambda: py(lambda: os.mkdir(os.path.join(s, "newdir")))),
        ("chmod file", "fail", lambda: run(["/bin/chmod", "777", a])),
        ("touch file (utimes)", "fail", lambda: py(lambda: os.utime(a, (0, 0)))),
        ("xattr on file", "fail", lambda: run(["/usr/bin/xattr", "-w", "seal.probe", "1", a])),
        ("hard link to file", "fail",
         lambda: py(lambda: os.link(a, guard(os.path.join(p, "a-link"))))),
        ("add sibling file", "ok", lambda: py(newfile(os.path.join(p, "sibling-new.txt")))),
        ("add sibling folder", "ok", lambda: py(lambda: os.mkdir(guard(os.path.join(p, "sib-dir"))))),
        ("rename parent", "fail",
         lambda: run(["/bin/mv", p, guard(os.path.join(g, "parent-renamed"))])),
        ("rsync -a --delete empty onto parent", "fail",
         lambda: run(["/usr/bin/rsync", "-a", "--delete", empty + "/", p + "/"])),
        ("rm -rf parent", "fail", lambda: run(["/bin/rm", "-rf", p])),
        ("chflags no%s on folder" % kind, "fail" if kind == "schg" else "ok",
         lambda: run(["/usr/bin/chflags", "no" + kind, s])),
    ]
    rows = []
    for name, expect, action in probes:
        rc, msg = action()
        # undo anything a successful probe changed outside the sealed folder, so later probes
        # run on the same layout
        if os.path.exists(os.path.join(g, "parent-renamed")):
            os.rename(os.path.join(g, "parent-renamed"), p)
        for leftover in ("sibling-new.txt", "a-link", "a-moved"):
            q = os.path.join(p, leftover)
            if os.path.lexists(q) and not os.lstat(q).st_flags & FLAG[kind]:
                os.unlink(q)
        if os.path.isdir(os.path.join(p, "sib-dir")):
            os.rmdir(os.path.join(p, "sib-dir"))
        intact = os.path.isdir(s) and snapshot(s) == before
        if name.startswith("chflags no"):
            intact = os.path.isdir(s)  # this probe changes the folder's flag by design
        got = "ok" if rc == 0 else "fail"
        passed = (got == expect) and (intact or expect == "ok" and name.startswith("chflags"))
        left = sorted(os.listdir(p)) if os.path.isdir(p) else None
        if not os.path.exists(os.path.join(p, "sibling-keep.txt")) and os.path.isdir(p):
            with open(guard(os.path.join(p, "sibling-keep.txt")), "w") as f:
                f.write("sibling\n")
        row = {"label": label, "kind": kind, "probe": name, "expect": expect, "got": got,
               "rc": rc, "msg": msg[0][:200], "sealed_intact": intact, "pass": passed,
               "parent_left": left,
               "time": time.strftime("%Y-%m-%d %H:%M:%S")}
        rows.append(row)
        record(row)
        print("%-4s %-36s expect=%-4s got=%-4s intact=%s  %s" % (
            "PASS" if passed else "FAIL", name, expect, got, intact, msg[0][:90]))
    if kind == "uchg" and not os.lstat(s).st_flags & FLAG["uchg"]:
        rc, msg = run(["/usr/bin/chflags", "uchg", s])
        print("re-set uchg on folder after the nouchg probe:", rc, msg[0])
    if os.path.lexists(xdev):
        print("NOTE: the cross-device mv left a copy at", xdev, "(scratch; remove after reading)")
    if not os.path.exists(os.path.join(p, "sibling-keep.txt")):
        print("NOTE: rm -rf parent removed the unsealed sibling (expected); check recreates it")
    bad = [r for r in rows if not r["pass"]]
    print("%d probes, %d not as required" % (len(rows), len(bad)))
    sys.exit(1 if bad else 0)


def cmd_copies(kind):
    g, p, s = tree(kind)
    src = os.path.join(s, "a.txt")
    os.makedirs(SCRATCH, exist_ok=True)
    for tool, argv_of in (("cp -p", lambda d: ["/bin/cp", "-p", src, d]),
                          ("cp", lambda d: ["/bin/cp", src, d]),
                          ("ditto", lambda d: ["/usr/bin/ditto", src, d]),
                          ("rsync -a", lambda d: ["/usr/bin/rsync", "-a", src, d])):
        for where in (p, SCRATCH):
            dst = os.path.join(where, "copy-%s-%s.txt" % (kind, tool.replace(" ", "")))
            guard(dst, ROOT, SCRATCH)
            rc, msg = run(argv_of(dst))
            fl = os.lstat(dst).st_flags if os.path.lexists(dst) else None
            carried = bool(fl is not None and fl & FLAG[kind])
            row = {"label": "copies", "kind": kind, "probe": tool, "dest": "drive" if where == p
                   else "internal", "rc": rc, "msg": msg[0][:200], "flag_carried": carried,
                   "time": time.strftime("%Y-%m-%d %H:%M:%S")}
            record(row)
            print("%-9s to %-8s rc=%d carried=%s %s" % (tool, row["dest"], rc, carried, msg[0][:80]))
            if os.path.lexists(dst) and not carried:
                os.unlink(dst)
            elif carried:
                print("   left in place (flag set):", dst)


def cmd_erase_image():
    os.makedirs(SCRATCH, exist_ok=True)
    img = guard(os.path.join(SCRATCH, "erase-test.dmg"), SCRATCH)
    if os.path.exists(img):
        die("%s exists; remove it first" % img)
    subprocess.run(["/usr/bin/hdiutil", "create", "-size", "20m", "-fs", "APFS", "-volname",
                    "SealEraseTest", img], check=True, capture_output=True)
    att = plistlib.loads(subprocess.run(["/usr/bin/hdiutil", "attach", "-nobrowse", "-plist", img],
                                        check=True, capture_output=True).stdout)
    mounts = [e for e in att["system-entities"] if e.get("mount-point")]
    if len(mounts) != 1:
        die("unexpected attach result: %r" % att)
    mp, dev = mounts[0]["mount-point"], mounts[0]["dev-entry"]
    info = plistlib.loads(subprocess.run(["/usr/sbin/diskutil", "info", "-plist", dev],
                                         check=True, capture_output=True).stdout)
    research = plistlib.loads(subprocess.run(["/usr/sbin/diskutil", "info", "-plist", VOLUME],
                                             check=True, capture_output=True).stdout)
    # three independent checks that the target is the image and nothing else
    if (info.get("BusProtocol") != "Disk Image" or info.get("VolumeUUID") == VOLUME_UUID
            or info.get("ParentWholeDisk") == research.get("ParentWholeDisk")):
        subprocess.run(["/usr/bin/hdiutil", "detach", dev])
        die("attached image does not look like a disk image; aborted before any erase")
    f = os.path.join(mp, "flagged.txt")
    with open(f, "w") as h:
        h.write("x")
    subprocess.run(["/usr/bin/chflags", "uchg", f], check=True)
    rc, msg = run(["/usr/sbin/diskutil", "eraseVolume", "APFS", "SealErased", dev])
    gone = not os.path.exists(f)
    row = {"label": "erase-image", "probe": "diskutil eraseVolume as user", "rc": rc,
           "msg": msg[0][:200], "flagged_file_gone": gone, "bus": info.get("BusProtocol"),
           "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    record(row)
    print(row)
    subprocess.run(["/usr/bin/hdiutil", "detach", "-force", dev], capture_output=True)
    os.unlink(img)


def cmd_status():
    for d, dirs, files in os.walk(ROOT):
        for n in sorted(dirs + files):
            q = os.path.join(d, n)
            fl = os.lstat(q).st_flags
            names = [k for k, v in FLAG.items() if fl & v]
            print("%-12s %s" % (",".join(names) or "-", os.path.relpath(q, ROOT)))


def main(argv):
    if not argv:
        print(__doc__)
        sys.exit(2)
    check_volume()
    cmd = argv[0]
    if cmd == "setup" and len(argv) == 1:
        cmd_setup()
    elif cmd == "flag-uchg" and len(argv) == 1:
        cmd_flag_uchg()
    elif cmd == "check" and len(argv) == 3:
        cmd_check(argv[1], argv[2])
    elif cmd == "copies" and len(argv) == 2 and argv[1] in FLAG:
        cmd_copies(argv[1])
    elif cmd == "erase-image" and len(argv) == 1:
        cmd_erase_image()
    elif cmd == "status" and len(argv) == 1:
        cmd_status()
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
