#!/usr/bin/python3 -I
"""Replace byte-identical files under DUP with APFS clones of their twin under KEEP.

Nothing is deleted: every path under DUP keeps the same bytes, mode and mtime.
Only files whose twin (same relative path) exists under KEEP, has the same size
and compares equal byte for byte are touched. Default is a dry run.

usage: clone_dedup.py KEEP DUP [--exclude NAME ...] [--apply]
"""
import argparse, filecmp, os, stat, subprocess, sys


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("keep")
    ap.add_argument("dup")
    ap.add_argument("--exclude", action="append", default=[],
                    help="top-level names under DUP to skip entirely")
    ap.add_argument("--min-bytes", type=int, default=64 * 1024)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    keep, dup = os.path.realpath(a.keep), os.path.realpath(a.dup)
    if keep == dup:
        sys.exit("keep and dup must differ")
    n = nbytes = skipped = errors = 0
    for root, dirs, files in os.walk(dup):
        rel_root = os.path.relpath(root, dup)
        if rel_root == ".":
            dirs[:] = [d for d in dirs if d not in a.exclude]
        for f in files:
            p = os.path.join(root, f)
            rel = os.path.relpath(p, dup)
            if rel_root == "." and f in a.exclude:
                continue
            q = os.path.join(keep, rel)
            try:
                sp, sq = os.lstat(p), os.lstat(q)
            except FileNotFoundError:
                skipped += 1
                continue
            if not (stat.S_ISREG(sp.st_mode) and stat.S_ISREG(sq.st_mode)):
                skipped += 1
                continue
            if sp.st_size != sq.st_size or sp.st_size < a.min_bytes or sp.st_ino == sq.st_ino:
                skipped += 1
                continue
            if not filecmp.cmp(p, q, shallow=False):
                skipped += 1
                continue
            n += 1
            nbytes += sp.st_size
            if a.apply:
                tmp = os.path.join(root, ".clonetmp." + f)
                try:
                    subprocess.run(["/bin/cp", "-c", q, tmp], check=True)
                    if os.path.getsize(tmp) != sp.st_size:
                        raise RuntimeError("size mismatch after clone")
                    os.chmod(tmp, stat.S_IMODE(sp.st_mode))
                    os.utime(tmp, ns=(sp.st_atime_ns, sp.st_mtime_ns))
                    os.replace(tmp, p)
                except Exception as e:  # leave the original in place
                    errors += 1
                    n -= 1
                    nbytes -= sp.st_size
                    if os.path.exists(tmp):
                        os.unlink(tmp)
                    print(f"ERROR {rel}: {e}", file=sys.stderr)
    verb = "cloned" if a.apply else "would clone"
    print(f"{verb} {n} files, {nbytes / 1e9:.2f} GB; skipped {skipped}; errors {errors}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
