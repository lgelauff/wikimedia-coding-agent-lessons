#!/usr/bin/python3 -I
"""The one fixed transfer script between hague and the Mac (storage policy v5, M5b; D28, D44;
Annex C step 5b). Run from the Mac.

Usage:
  hague_pull.py plan pull DATASET REMOTE_PATH LOCAL_DEST
                         list the remote files with their sha256 and write a plan; prints its
                         digest. Reads only; changes nothing anywhere.
  hague_pull.py plan push DATASET LOCAL_PATH REMOTE_DEST
                         hash the local files and write a plan; prints its digest.
  hague_pull.py run DIGEST
                         carry out one plan, by its digest only: no free paths.
  hague_pull.py recheck DATASET REMOTE_PATH
                         read the hash list of a registered hague copy over ssh and compare it
                         with the row's manifest (F3). Reads only. A match lets that copy stand
                         in for the last local copy in custody.py's gate for 24 h, but only
                         when run under sudo: the gate trusts root-written records only
                         (ssh itself runs as the caller).

A pull fetches exactly the plan's files into a transit folder beside the destination and checks
every file's sha256 on arrival. A file not in the plan, a missing file or a wrong hash fails the
run: the transit folder is removed, nothing is renamed, no receipt is written, and hague is
untouched (the script never writes or deletes on hague during a pull). A push uploads into a
transit folder on hague, re-hashes there, and renames into place only when every hash matches;
a failed push leaves its transit folder on hague and reports it (this script deletes nothing on
hague). Nothing is ever overwritten. Personal data is refused unless the project's confirmed
data card names the destination in may_live. Plans expire after 7 days.

The script wraps ssh and rsync, which are never allowlisted: each run is Lodewijk's to allow
(policy section 6). It loads custody.py from its own folder by path, so the installed pair in
/usr/local/bin is used together and nothing from a checkout or the current folder is imported.
"""
import hashlib
import importlib.util
import json
import os
import re
import re
import shlex
import shutil
import subprocess
import sys

HOST = "hague"                  # the ssh alias, as in the rest of the repo's docs
SSH = "/usr/bin/ssh"
RSYNC = "/usr/bin/rsync"      # openrsync on this Mac (protocol 29): no --protect-args (E3022)
# What may reach the remote shell. Without --protect-args the remote path is split and expanded
# by the shell on hague, so a plan whose remote path or file names hold anything else is refused,
# and the remote path is quoted as well (E3022).
SAFE_NAME = re.compile(r"^[A-Za-z0-9._/+=,@%-]+$")
TRANSFER_DAYS = 7


def load_custody():
    here = os.path.dirname(os.path.realpath(__file__))
    spec = importlib.util.spec_from_file_location("custody_for_pull", os.path.join(here, "custody.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


C = load_custody()
Refused = C.Refused


class SshTransport:
    """Every remote action this script can take. The tests replace it with a local stand-in."""

    def __init__(self, host=HOST, as_user=None):
        self.host = host
        self.as_user = as_user          # (uid, gid, home): under sudo, ssh runs as the caller

    def _ssh(self, command):
        kw = {}
        if self.as_user:
            uid, gid, home = self.as_user
            kw = {"user": uid, "group": gid, "extra_groups": [], "env": {"HOME": home, "PATH": "/usr/bin:/bin"}}
        r = subprocess.run([SSH, "-o", "BatchMode=yes", self.host, command],
                           capture_output=True, text=True, errors="surrogateescape", **kw)
        if r.returncode != 0:
            raise Refused("ssh %s failed (%d): %s" % (self.host, r.returncode, r.stderr.strip()[:300]))
        return r.stdout

    def hashes(self, remote_path):
        """{relative path: sha256} of every file under remote_path; symlinks refused."""
        q = shlex.quote(remote_path)
        out = self._ssh("set -e; test -d %s || test -f %s; "
                        "if [ -n \"$(find %s -type l -print -quit)\" ]; then echo SYMLINK; exit 3; fi; "
                        "if [ -f %s ]; then cd \"$(dirname %s)\" && sha256sum -- \"$(basename %s)\"; "
                        "else cd %s && find . -type f -print0 | sort -z | xargs -0 -r sha256sum --; fi"
                        % (q, q, q, q, q, q, q))
        return parse_sums(out)

    def is_dir(self, remote_path):
        q = shlex.quote(remote_path)
        return self._ssh("if [ -d %s ] && [ ! -L %s ]; then echo dir; else echo other; fi"
                         % (q, q)).strip() == "dir"

    def exists(self, remote_path):
        q = shlex.quote(remote_path)
        return self._ssh("if [ -e %s ] || [ -L %s ]; then echo yes; else echo no; fi" % (q, q)).strip() == "yes"

    def remote(self, path):
        return remote_arg(self.host, path)

    def fetch(self, remote_path, rels, transit, single):
        """Copy exactly rels from remote_path into transit (a new local folder)."""
        os.mkdir(transit)
        lst = os.path.join(transit, ".files-from")
        with open(lst, "w") as f:
            f.write("".join(r + "\n" for r in rels))
        r = subprocess.run(fetch_argv(self.remote, remote_path, lst, transit, single),
                           capture_output=True, text=True)
        os.unlink(lst)
        if r.returncode != 0:
            raise Refused("rsync failed (%d): %s" % (r.returncode, r.stderr.strip()[:300]))

    def put(self, local_path, rels, remote_transit, single):
        q = shlex.quote(remote_transit)
        self._ssh("mkdir %s" % q)
        r = subprocess.run(put_argv(self.remote, local_path, remote_transit, single),
                           input="".join(r + "\n" for r in rels), capture_output=True, text=True)
        if r.returncode != 0:
            raise Refused("rsync failed (%d): %s" % (r.returncode, r.stderr.strip()[:300]))

    def rename(self, remote_from, remote_to):
        a, b = shlex.quote(remote_from), shlex.quote(remote_to)
        self._ssh("set -e; test ! -e %s; mv -n %s %s; test -e %s" % (b, a, b, b))


def remote_arg(host, path):
    """host:path for rsync, the path quoted for the remote shell (E3022)."""
    return "%s:%s" % (host, shlex.quote(path))


def fetch_argv(remote, remote_path, lst, transit, single):
    """rsync's argv for a pull; REMOTE turns a hague path into rsync's source argument."""
    src_dir = os.path.dirname(remote_path) + "/" if single else remote_path.rstrip("/") + "/"
    return [RSYNC, "-rt", "--files-from=" + lst, remote(src_dir), transit + "/"]


def put_argv(remote, local_path, remote_transit, single):
    """rsync's argv for a push; the file list comes on stdin."""
    src_dir = os.path.dirname(local_path) + "/" if single else local_path.rstrip("/") + "/"
    return [RSYNC, "-rt", "--files-from=-", src_dir, remote(remote_transit + "/")]


def check_names(remote_path, rels):
    """E3022: without --protect-args, a remote path or file name with whitespace or a shell
    metacharacter would be split or expanded on hague: refuse the plan."""
    bad = [x for x in [remote_path] + sorted(rels) if not SAFE_NAME.match(x) or x.startswith("-")]
    if bad:
        raise Refused("names rsync cannot pass safely to hague's shell (whitespace or shell "
                      "characters; only letters, digits and ._/+=,@%%- are allowed): %s"
                      % ", ".join(repr(x) for x in bad[:5]))


def parse_sums(text):
    if text.strip() == "SYMLINK":
        raise Refused("the remote path is or contains a symlink")
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([0-9a-f]{64}) [ *](.+)$", line)
        if not m:
            raise Refused("unexpected line from the remote hash list: %r" % line[:80])
        rel = os.path.normpath(m.group(2))
        if rel.startswith("..") or os.path.isabs(rel):
            raise Refused("remote file outside its folder: %s" % rel)
        out[rel] = m.group(1)
    if not out:
        raise Refused("the remote path holds no files")
    return out


def allowed_personal(cfg, ds_rows, project, dest_location):
    """None if the transfer may go ahead; else why personal data is refused here."""
    why = C.personal(cfg, ds_rows, project)
    if not why:
        return None
    for proj in {r["project"] for r in ds_rows} | ({project} if project else set()):
        card = C.read_card(cfg, proj)
        if card and card["confirmed"] and dest_location in card["may_live"]:
            return None
    return "personal data (%s) and no confirmed data card allows %s" % (why, dest_location)


def dataset_rows(cfg, dataset):
    rows = C.read_tsv(cfg.register)
    return [r for r in C.live(rows) if r["dataset_id"] == dataset]


def plan_pull(cfg, dataset, remote_path, local_dest, transport):
    if not os.path.isabs(remote_path) or not os.path.isabs(local_dest):
        raise Refused("paths must be absolute")
    local_dest = os.path.normpath(local_dest)
    if not any(C.strictly_under(local_dest, r) for r in cfg.dest_roots + [cfg.trash]):
        raise Refused("destination is not under a fixed destination")
    if os.path.lexists(local_dest):
        raise Refused("destination exists; nothing is overwritten: %s" % local_dest)
    ds_rows = dataset_rows(cfg, dataset)
    if not ds_rows:
        raise Refused("no live register rows for %s" % dataset)
    if not any(r["location"] == "hague" and os.path.isabs(r["path"]) and C.under(remote_path, r["path"])
               for r in ds_rows):
        raise Refused("%s is not at or under a hague row of %s; the card check would read the wrong "
                      "dataset (V1-B3)" % (remote_path, dataset))
    dloc = "drive" if C.under(local_dest, cfg.drive) else "mac"
    why = allowed_personal(cfg, ds_rows, None, dloc)
    if why:
        raise Refused(why)
    check_names(remote_path, [])
    files = transport.hashes(remote_path)
    check_names(remote_path, files)
    single = not transport.is_dir(remote_path)
    return {"kind": "pull", "dataset_id": dataset, "host": HOST, "remote_path": remote_path,
            "local_dest": local_dest, "files": files, "single": single}


def plan_push(cfg, dataset, local_path, remote_dest, transport):
    local_path = C.check_real(local_path, "source")
    if C.is_denied(local_path, cfg):
        raise Refused("source is in a denied folder")
    if not os.path.isabs(remote_dest):
        raise Refused("remote destination must be absolute")
    check_names(remote_dest, [])
    ds_rows = dataset_rows(cfg, dataset)
    if not ds_rows:
        raise Refused("no live register rows for %s" % dataset)
    if not any(r["location"] in C.LOCAL and os.path.isabs(r["path"]) and C.under(local_path, r["path"])
               for r in ds_rows):
        raise Refused("%s is not at or under a Mac or drive row of %s (V1-B3)" % (local_path, dataset))
    why = allowed_personal(cfg, ds_rows, None, "hague")
    if why:
        raise Refused(why)
    if transport.exists(remote_dest):
        raise Refused("remote destination exists; nothing is overwritten: %s" % remote_dest)
    files, _ = C.manifest_of(local_path)
    check_names(remote_dest, files)
    return {"kind": "push", "dataset_id": dataset, "host": HOST, "local_path": local_path,
            "remote_dest": remote_dest, "files": files, "single": os.path.isfile(local_path)}


def recheck(cfg, dataset, remote_path, transport):
    """F3 (Lodewijk, 2026-12-07: option 3): re-hash a hague copy where it lies, read-only, and
    record the result for custody.py's gate. Never writes or deletes on hague."""
    if not os.path.isabs(remote_path):
        raise Refused("remote path must be absolute")
    remote_path = os.path.normpath(remote_path)
    rows = [r for r in dataset_rows(cfg, dataset)
            if r["location"] == "hague" and os.path.normpath(r["path"]) == remote_path]
    if not rows:
        raise Refused("no live hague row of %s at exactly %s" % (dataset, remote_path))
    want = C.manifest_hash(rows[0])
    if not want:
        raise Refused("the row has no sha256 manifest hash to compare with")
    files = transport.hashes(remote_path)
    got = C.manifest_sha(files)
    if got != want:
        C.log(cfg, "recheck-failed", dataset=dataset, path=remote_path, manifest=got, want=want)
        raise Refused("hague:%s does not match its row: manifest %s, row %s"
                      % (remote_path, got[:16], want[:16]))
    C.store_manifest(cfg, files)
    command = "hague_pull.py recheck %s %s" % (shlex.quote(dataset), shlex.quote(remote_path))
    record = {"location": "hague", "path": remote_path, "dataset_id": dataset, "manifest": got,
              "files": len(files), "command": command}
    rooted = os.getuid() == cfg.root_uid
    if rooted:                          # the only record the gate and ingest trust (D49-2, -3)
        C.write_root_record(cfg, "rechecks", record)
    else:                               # as the caller: informational, ignored by gate and ingest
        C.append_line(os.path.join(cfg.state, "rechecks.jsonl"),
                      dict(record, epoch=cfg.now(), time=C.stamp(cfg)))
    # D49-2: the recheck is the hague copy's verify receipt; ingest takes it only when a root
    # recheck record with the same path and manifest backs it (V3b L3)
    C.write_receipt(cfg, {"kind": "verify", "path": remote_path, "location": "hague",
                          "volume_uuid": "", "bytes": None, "files": len(files),
                          "manifest_sha256": got, "command": command, "exit_code": 0,
                          "dataset_ids": [dataset], "previous_manifest": [want], "changed": False,
                          "flagged": False, "personal": False})
    C.log(cfg, "recheck", dataset=dataset, path=remote_path, manifest=got, root_written=rooted)
    return got


def save(cfg, plan):
    digest, plan = C.save_plan(cfg, plan)
    C.log(cfg, "transfer-plan", digest=digest, kind=plan["kind"], dataset=plan["dataset_id"],
          files=len(plan["files"]))
    return digest, plan


def run(cfg, digest, transport):
    full, plan = C.load_plan(cfg, digest)
    if plan.get("kind") not in ("pull", "push"):
        raise Refused("plan %s is not a transfer plan" % full[:12])
    if cfg.now() - plan["created"] >= TRANSFER_DAYS * C.DAY:
        raise Refused("plan %s is older than 7 days: make a new one" % full[:12])
    check_names(plan["remote_path"] if plan["kind"] == "pull" else plan["remote_dest"], plan["files"])
    if plan["kind"] == "pull":
        return run_pull(cfg, full, plan, transport)
    return run_push(cfg, full, plan, transport)


def run_pull(cfg, full, plan, transport):
    dest = plan["local_dest"]
    if os.path.lexists(dest):
        raise Refused("destination exists; nothing is overwritten: %s" % dest)
    if C.under(dest, cfg.drive):
        C.check_volume(cfg.drive, cfg.drive_uuid, cfg)
    C.safe_makedirs(os.path.dirname(dest))          # never through a symlink (V1-B7)
    transit = "%s.pull-transit-%s" % (dest, full[:12])
    if os.path.lexists(transit):
        raise Refused("transit folder in the way: %s" % transit)
    rels = sorted(plan["files"])
    try:
        transport.fetch(plan["remote_path"], rels, transit, plan["single"])
        got, _ = C.manifest_of(transit)
        extra = sorted(set(got) - set(plan["files"]))
        missing = sorted(set(plan["files"]) - set(got))
        wrong = sorted(k for k in set(got) & set(plan["files"]) if got[k] != plan["files"][k])
        if extra or missing or wrong:
            raise Refused("arrival check failed: %s" % "; ".join(
                ["not in the plan: %s" % ", ".join(extra[:5])] * bool(extra) +
                ["missing: %s" % ", ".join(missing[:5])] * bool(missing) +
                ["wrong hash: %s" % ", ".join(wrong[:5])] * bool(wrong)))
        if os.path.lexists(dest):
            raise Refused("destination appeared during the pull; nothing is overwritten")
        if plan["single"]:
            os.rename(os.path.join(transit, rels[0]), dest)
            os.rmdir(transit)
        else:
            os.rename(transit, dest)
    except BaseException as e:
        if os.path.lexists(transit):
            shutil.rmtree(transit)
        C.log(cfg, "pull-failed", digest=full, why=str(e))
        raise
    sha = C.manifest_sha(plan["files"])
    C.store_manifest(cfg, plan["files"])
    C.RUN_COPIES.add(dest)
    C.append_line(os.path.join(cfg.state, "copies.jsonl"),
                  {"path": dest, "source": "%s:%s" % (plan["host"], plan["remote_path"]),
                   "manifest": sha, "epoch": cfg.now(), "time": C.stamp(cfg)})
    dloc = "drive" if C.under(dest, cfg.drive) else "mac"
    C.write_receipt(cfg, {"kind": "verify", "path": dest, "location": dloc,
                          "volume_uuid": cfg.drive_uuid if dloc == "drive" else "",
                          "bytes": C.bytes_now(dest), "files": len(plan["files"]),
                          "manifest_sha256": sha,
                          "command": "hague_pull.py run %s" % full,
                          "method": "sha256 of every file on arrival",
                          "exit_code": 0, "dataset_ids": [plan["dataset_id"]],
                          "previous_manifest": [], "changed": False, "flagged": False,
                          "personal": False, "pulled_from": plan["remote_path"], "plan": full})
    C.log(cfg, "pull", digest=full, dest=dest, manifest=sha)
    return dest


def run_push(cfg, full, plan, transport):
    src = C.check_real(plan["local_path"], "source")
    now, _ = C.manifest_of(src)
    if now != plan["files"]:
        raise Refused("the local files changed since the plan; make a new one")
    if transport.exists(plan["remote_dest"]):
        raise Refused("remote destination exists; nothing is overwritten")
    transit = "%s.push-transit-%s" % (plan["remote_dest"], full[:12])
    if transport.exists(transit):
        raise Refused("remote transit folder in the way: %s" % transit)
    rels = sorted(plan["files"])
    transport.put(src, rels, transit, plan["single"])
    got = transport.hashes(transit)
    if got != plan["files"]:
        C.log(cfg, "push-failed", digest=full, transit=transit)
        raise Refused("arrival check on hague failed; the transit folder %s stays there for the "
                      "custodian, nothing was renamed" % transit)
    if plan["single"]:
        transport.rename(transit + "/" + rels[0], plan["remote_dest"])
    else:
        transport.rename(transit, plan["remote_dest"])
    C.log(cfg, "push", digest=full, dest=plan["remote_dest"], manifest=C.manifest_sha(plan["files"]))
    return plan["remote_dest"]


def main(argv, transport=None):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 2
    print("hague_pull.py sha256 %s" % C.sha256_file(os.path.realpath(__file__)))
    try:
        uid, gid, home, sudo = C.caller()
        if sudo and argv[0] != "recheck":
            raise Refused("run as yourself, not under sudo; only recheck runs under sudo")
        cfg = C.Cfg(home)
        transport = transport or SshTransport(as_user=(uid, gid, home) if sudo else None)
        if argv[0] == "plan" and len(argv) == 5 and argv[1] in ("pull", "push"):
            fn = plan_pull if argv[1] == "pull" else plan_push
            digest, plan = save(cfg, fn(cfg, argv[2], argv[3], argv[4], transport))
            print("plan %s  %s %s  %d files  manifest %s" % (
                digest[:12], plan["kind"], plan["dataset_id"], len(plan["files"]),
                C.manifest_sha(plan["files"])[:16]))
            return 0
        if argv[0] == "run" and len(argv) == 2:
            print("DONE %s" % run(cfg, argv[1], transport))
            return 0
        if argv[0] == "run":
            raise Refused("run takes a plan digest and nothing else")
        if argv[0] == "recheck" and len(argv) == 3:
            print("MATCH %s" % recheck(cfg, argv[1], argv[2], transport))
            return 0
    except Refused as e:
        print("hague_pull: %s" % e, file=sys.stderr)
        return 2
    except OSError as e:
        print("hague_pull: %s" % e, file=sys.stderr)
        return 2
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
