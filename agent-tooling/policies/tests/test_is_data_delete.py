"""Tests for the data-delete policy (storage policy v5, M2 hook; Annex C step 9).

Annex C 9: each blocked shape on a data path exits non-zero, including `find -exec rm`,
`xargs rm`, `bash -c "rm -r ..."`, `chflags nouchg`, `git worktree remove` on any worktree, `mv`
into a scratch root, and the erase shapes; the same commands outside data paths pass; `rm -r` in
marked scratch and on a listed build folder passes; `rm` on an ignored `data/` folder does not
pass; `custody.py retire` passes.

Not covered, by design, and stated here as Annex C asks: scripts that delete through their own
code (shutil.rmtree and the like) and the app's buttons. The hook matches command shapes only;
M1 (the seal) and M1b (the user-immutable flag) cover what it cannot see.

MutantControls: each check removed, its test must fail.

Run: python3 -m unittest agent-tooling.policies.tests.test_is_data_delete
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "is_data_delete.py"
_STAGED = os.path.expanduser("~/agent/staging/storage-policy/test-roots")  # public-text: ok (documented agent hub, AGENTS.md)
TEST_ROOT = os.path.realpath(os.environ.get("CUSTODY_TEST_ROOT") or (
    _STAGED if os.path.isdir(_STAGED) else tempfile.gettempdir()))


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


policy = load(SCRIPT, "is_data_delete_under_test")
COLS = ["dataset_id", "project", "owner", "what", "class", "location", "path", "bytes", "sha256_manifest",
        "verified_at", "verified_how", "keep_register", "rebuild", "status", "updated_at", "updated_by", "note"]


class Base(unittest.TestCase):
    P = policy

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="deleteguard-", dir=TEST_ROOT))
        self.home = os.path.join(self.tmp, "home")
        self.data = os.path.join(self.home, "agent", "data", "repo")
        self.scratch = os.path.join(self.home, "agent", "scratch")
        self.repo = os.path.join(self.home, "dev", "repo")
        self.wt = os.path.join(self.repo, ".claude", "worktrees", "w1")
        self.outside = os.path.join(self.tmp, "elsewhere")
        self.drive = os.path.join(self.tmp, "Research")
        self.docs = os.path.join(self.home, "Documents", "kept")
        for d in (self.data + "/set", self.scratch, self.repo + "/src", self.repo + "/data/raw",
                  self.wt + "/.claude", self.outside, self.drive + "/datasets", self.docs):
            os.makedirs(d)
        self.reg = os.path.join(self.home, "agent", "notes", "data-locations", "DATA-LOCATIONS.tsv")
        os.makedirs(os.path.dirname(self.reg))
        self.rows = [self.row("repo/set", "mac", self.data + "/set"), self.row("docs/kept", "mac", self.docs)]
        self.save()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def row(self, ds, loc, path, status="present"):
        r = {c: "" for c in COLS}
        r.update(dataset_id=ds, location=loc, path=path, status=status)
        return r

    def save(self):
        with open(self.reg, "w") as f:
            f.write("\t".join(COLS) + "\n")
            for r in self.rows:
                f.write("\t".join(r[c] for c in COLS) + "\n")

    def ctx(self):
        return self.P.Ctx(self.home, drive=self.drive)

    def judge(self, cmd, cwd=None):
        return self.P.judge(cmd, cwd or self.outside, self.ctx())[0]

    def blocks(self, cmd, cwd=None):
        why = self.judge(cmd, cwd)
        self.assertTrue(why, "should block: %s" % cmd)
        return why

    def passes(self, cmd, cwd=None):
        self.assertIsNone(self.judge(cmd, cwd), "should pass: %s" % cmd)

    def job(self, lease=True):
        open(os.path.join(self.scratch, ".custody-scratch-root"), "w").close()
        j = os.path.join(self.scratch, "job1")
        os.makedirs(j, exist_ok=True)
        if lease:
            with open(os.path.join(j, ".custody-lease"), "w") as f:
                json.dump({"owner": "s", "created": time.time(), "expires": time.time() + 3600}, f)
        return j


class TestStep9(Base):
    def test_S9_rm_r_on_the_data_root_blocks(self):
        self.blocks("rm -rf %s/set" % self.data)
        self.blocks("rm %s/set/a.csv" % self.data)

    def test_S9_find_exec_rm_blocks(self):
        self.blocks("find %s -name '*.tmp' -exec rm {} +" % self.data)

    def test_S9_find_delete_blocks(self):
        self.blocks("find %s -type f -delete" % self.data)

    def test_S9_xargs_rm_blocks(self):
        self.blocks("find %s -name x | xargs rm -f" % self.data)
        self.blocks("cat list.txt | xargs -0 rm")              # targets from stdin: unknown

    def test_S9_bash_c_rm_blocks(self):
        self.blocks('bash -c "rm -r %s/set"' % self.data)
        self.blocks("sh -c 'cd /; eval \"rm -rf %s\"'" % self.data)

    def test_S9_chflags_nouchg_blocks(self):
        self.blocks("chflags -R nouchg %s/set" % self.data)
        self.blocks("/usr/bin/chflags nouchg %s/datasets" % self.drive)

    def test_S9_git_worktree_remove_blocks_on_any_worktree(self):
        self.blocks("git worktree remove /tmp/whatever")
        self.blocks("git -C %s worktree remove --force w1" % self.repo)

    def test_S9_git_clean_blocks_but_a_dry_run_passes(self):
        self.blocks("git clean -fdx", cwd=self.repo)
        self.passes("git clean -n -d", cwd=self.repo)

    def test_S9_mv_into_a_scratch_root_blocks(self):
        self.job()
        self.blocks("mv %s/big.bin %s/job1/" % (self.outside, self.scratch))

    def test_S9_mv_out_of_a_data_path_blocks(self):
        self.blocks("mv %s/set %s/" % (self.data, self.outside))

    def test_S9_rsync_delete_blocks(self):
        self.blocks("rsync -a --delete src/ %s/set/" % self.data, cwd=self.repo)

    def test_S9_erase_shapes_block(self):
        for cmd in ("diskutil eraseDisk APFS X disk4", "diskutil apfs deleteVolume disk5s2",
                    "sudo newfs_apfs /dev/disk4s1", "dd if=/dev/zero of=/dev/rdisk4 bs=1m",
                    "hdiutil detach %s" % self.drive, "diskutil zeroDisk disk4"):
            self.blocks(cmd)

    def test_S9_the_same_commands_outside_data_paths_pass(self):
        o = self.outside
        for cmd in ("rm -rf %s/x" % o, "find %s -delete" % o, "find %s -exec rm {} +" % o,
                    "chflags nouchg %s/f" % o, "rsync -a --delete a/ %s/b/" % o, "mv %s/a %s/b" % (o, o),
                    "rm -r %s/src/old" % self.repo, "hdiutil attach %s/img.dmg" % o):
            self.passes(cmd, cwd=o)

    def test_S9_rm_r_in_marked_scratch_with_a_lease_passes(self):
        j = self.job()
        self.passes("rm -rf %s" % j)
        self.passes("rm -rf tmp", cwd=j)

    def test_S9_scratch_without_a_lease_blocks(self):
        j = self.job(lease=False)
        self.blocks("rm -rf %s" % j)

    def test_S9_scratch_with_a_register_row_beneath_blocks(self):
        j = self.job()
        self.rows.append(self.row("x/y", "mac", j + "/kept"))
        self.save()
        self.blocks("rm -rf %s" % j)

    def test_S9_rm_r_on_a_build_folder_passes(self):
        self.passes("rm -rf node_modules .venv", cwd=self.repo)
        # inside a worktree's .claude/ (a data path) a build folder is still allowed
        self.passes("rm -rf .claude/tools/.venv .claude/tools/__pycache__", cwd=self.wt)

    def test_S9_a_build_folder_in_the_data_root_does_not_pass(self):
        self.blocks("rm -rf %s/build" % self.data)

    def test_S9_rm_on_an_ignored_data_folder_does_not_pass(self):
        self.blocks("rm -r data/raw", cwd=self.repo)

    def test_S9_custody_retire_passes(self):
        self.passes("/usr/local/bin/custody.py retire %s/set" % self.data)

    def test_S9_a_worktrees_claude_folder_is_a_data_path(self):
        self.blocks("rm -r .claude/notes", cwd=self.wt)

    def test_S9_a_whole_worktree_folder_is_a_data_path(self):
        self.blocks("rm -rf %s" % self.wt)

    def test_S9_a_registered_path_outside_the_data_root_is_a_data_path(self):
        self.blocks("rm -r %s" % self.docs)

    def test_S9_a_target_that_contains_a_data_path_blocks(self):
        self.blocks("rm -rf %s/agent" % self.home)

    def test_S9_an_unresolved_target_is_treated_as_data(self):
        self.blocks('rm -rf "$TARGET"')

    def test_S9_relative_paths_resolve_against_the_working_folder(self):
        self.blocks("rm -rf set", cwd=self.data)


    def test_V1A2_a_newline_separates_commands(self):
        self.blocks("echo hi\nrm -rf %s/set" % self.data)
        self.passes("echo 'a\nrm -rf %s/set'" % self.data)

    def test_V1A3_cd_is_followed(self):
        self.blocks("cd %s && rm -rf set" % self.data)
        self.blocks('cd "$X" && rm -rf y')
        self.passes("cd %s && rm -rf y" % self.outside, cwd=self.data)

    def test_V1A4_xargs_options_with_values_do_not_hide_rm(self):
        self.blocks("find %s -name x | xargs -n 1 rm -f" % self.data)
        self.blocks("find %s -name x | xargs -I {} rm {}" % self.data)

    def test_V1A5_a_heredoc_run_by_a_shell_is_judged(self):
        self.blocks("bash <<EOF\nrm -rf %s/set\nEOF" % self.data)
        self.passes("cat <<EOF\nrm -rf %s/set\nEOF" % self.data)

    def test_V1A6_find_exec_sh_c_rm_blocks(self):
        self.blocks("find %s -name x -exec sh -c 'rm -f \"$1\"' _ {} \\;" % self.data)
        self.passes("find %s -name x -exec sh -c 'rm -f \"$1\"' _ {} \\;" % self.outside)

    def test_V1A7_the_custody_state_is_a_data_path(self):
        self.blocks("rm -rf %s/agent/notes/data-locations/custody" % self.home)

    def test_V1A7b_receipts_waiting_in_a_main_checkout_are_a_data_path(self):
        self.blocks("rm -rf .claude/receipts", cwd=self.repo)


class TestInvocation(Base):
    def test_cli_exit_codes(self):
        env = dict(os.environ, HOME=self.home)
        r = subprocess.run([sys.executable, str(SCRIPT), "--cwd", self.outside, "rm -rf %s/set" % self.data],
                           env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        r = subprocess.run([sys.executable, str(SCRIPT), "--cwd", self.outside, "ls -la"], env=env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        r = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)


MUTANTS = [
    ("test_S9_rm_r_on_the_data_root_blocks", '        if cmd in ("rm", "unlink"):', "        if False:"),
    ("test_S9_find_exec_rm_blocks", 'deleting = "-delete" in args or any(', 'deleting = "-delete" in args or False and any('),
    ("test_S9_find_delete_blocks", 'deleting = "-delete" in args or any(', "deleting = False or any("),
    ("test_S9_xargs_rm_blocks", '            if any(a.rsplit("/", 1)[-1] in ("rm", "unlink") for a in args):', "            if False:"),
    ("test_V1A2_a_newline_separates_commands", '    text = newlines_to_separators(_HEREDOC.sub(" ", command))',
     '    text = _HEREDOC.sub(" ", command)'),
    ("test_V1A3_cd_is_followed", "                self.change_dir(words)\n                continue", "                continue"),
    ("test_V1A4_xargs_options_with_values_do_not_hide_rm",
     '            if any(a.rsplit("/", 1)[-1] in ("rm", "unlink") for a in args):',
     '            rest = [a for a in args if not a.startswith("-")]\n            if rest and rest[0] in ("rm", "unlink"):'),
    ("test_V1A5_a_heredoc_run_by_a_shell_is_judged",
     '            if words and words[0].rsplit("/", 1)[-1] in SHELLS and "-c" not in words:', "            if False:"),
    ("test_V1A6_find_exec_sh_c_rm_blocks", "                    deleting = deleting or inner.shape", "                    pass"),
    ("test_V1A7_the_custody_state_is_a_data_path", "    if overlaps(path, custody):", "    if False:"),
    ("test_V1A7b_receipts_waiting_in_a_main_checkout_are_a_data_path",
     '            if rel[1:3] == [".claude", "receipts"]:', "            if False:"),
    ("test_S9_bash_c_rm_blocks", '        if cmd in SHELLS and "-c" in args and depth < 5:', "        if False:"),
    ("test_S9_chflags_nouchg_blocks", '        if cmd == "chflags":', "        if False:"),
    ("test_S9_git_worktree_remove_blocks_on_any_worktree",
     '            if sub[:2] == ["worktree", "remove"] or sub[:2] == ["worktree", "prune"]:', "            if False:"),
    ("test_S9_git_clean_blocks_but_a_dry_run_passes", '            if sub[:1] == ["clean"] and not any(',
     "            if False and not any("),
    ("test_S9_mv_into_a_scratch_root_blocks", "                    if sp is UNRESOLVED or not scratch_root(self.ctx, sp):",
     "                    if False:"),
    ("test_S9_mv_out_of_a_data_path_blocks", '            why = self.on_data("mv out of", srcs)', "            why = None"),
    ("test_S9_rsync_delete_blocks", '        if cmd == "rsync" and any(', "        if False and any("),
    ("test_S9_erase_shapes_block", "            if ops and (ERASE_DISKUTIL.match(ops[0]) or",
     "            if False and (ERASE_DISKUTIL.match(ops[0]) or"),
    ("test_S9_the_same_commands_outside_data_paths_pass", "    return None\n\n\ndef allowed_scratch",
     '    return "everything is data"\n\n\ndef allowed_scratch'),
    ("test_S9_rm_r_in_marked_scratch_with_a_lease_passes", "                if not allowed_scratch(self.ctx, p):",
     "                if True:"),
    ("test_S9_scratch_without_a_lease_blocks", "    if not os.path.isfile(os.path.join(job, LEASE_FILE)):\n        return False",
     "    if False:\n        return False"),
    ("test_S9_scratch_with_a_register_row_beneath_blocks",
     '    return not any(under(r["path"], job) for r in (ctx.rows() or []))', "    return True"),
    ("test_S9_rm_r_on_a_build_folder_passes", "            if allow_build and allowed_build(self.ctx, p):", "            if False:"),
    ("test_S9_a_build_folder_in_the_data_root_does_not_pass",
     "    return not (overlaps(path, ctx.data_root) or overlaps(path, ctx.drive))", "    return True"),
    ("test_S9_rm_on_an_ignored_data_folder_does_not_pass", '            if "data" in rel[1:]:', "            if False:"),
    ("test_S9_custody_retire_passes", "        if cmd in (\"rm\", \"unlink\"):",
     '        if cmd in ("rm", "unlink") or cmd == "custody.py":'),
    ("test_S9_a_worktrees_claude_folder_is_a_data_path",
     '    if re.search(r"/\\.claude/worktrees/[^/]+/\\.claude(/|$)", path + "/"):', "    if False:"),
    ("test_S9_a_whole_worktree_folder_is_a_data_path",
     '                    len(rel) == 4 and rel[1:3] == [".claude", "worktrees"]):', "                    False):"),
    ("test_S9_a_registered_path_outside_the_data_root_is_a_data_path", '        if overlaps(path, r["path"]):',
     "        if False:"),
    ("test_S9_a_target_that_contains_a_data_path_blocks", "    return under(path, top) or under(top, path)",
     "    return under(path, top)"),
    ("test_S9_an_unresolved_target_is_treated_as_data", '    if "$" in t or "`" in t or t.startswith("~"):',
     "    if False:"),
    ("test_S9_relative_paths_resolve_against_the_working_folder",
     "    p = t if os.path.isabs(t) else os.path.join(cwd, t)", '    p = t if os.path.isabs(t) else os.path.join("/", t)'),
]


def run_mutant(meth, old, new):
    src = SCRIPT.read_text()
    if src.count(old) != 1:
        raise AssertionError("mutant text for %s occurs %d times" % (meth, src.count(old)))
    d = tempfile.mkdtemp(prefix="mutant-", dir=TEST_ROOT)
    try:
        p = os.path.join(d, "is_data_delete.py")
        Path(p).write_text(src.replace(old, new))
        mod = load(p, "deleteguard_mutant_%d" % abs(hash(meth)))
        mutant_cls = type("MutantStep9", (TestStep9,), {"P": mod})
        result = unittest.TestResult()
        mutant_cls(meth).run(result)
        return not result.wasSuccessful()
    finally:
        shutil.rmtree(d, ignore_errors=True)


class MutantControls(unittest.TestCase):
    def test_every_mutant_is_killed_by_its_test(self):
        survived = [m[0] for m in MUTANTS if not run_mutant(*m)]
        self.assertEqual(survived, [])

    def test_every_step9_test_has_a_mutant(self):
        covered = {m[0] for m in MUTANTS}
        missing = [n for n in dir(TestStep9) if n.startswith("test_") and n not in covered]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
