"""Tests for check_rc_capture.py: it must catch the rc=0 wrapper bug (ADR2-9)."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import check_rc_capture as crc  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(HERE), "check_rc_capture.py")


def lines(text):
    return [no for no, _ in crc.check_text(text)]


class TheBugIsReal(unittest.TestCase):
    """Show the failure class exists, so the guard is not guarding a myth."""

    @unittest.skipUnless(shutil.which("bash"), "bash not available")
    def test_dollar_question_after_substitution_reads_zero(self):
        out = subprocess.run(
            ["bash", "-c", 'false; echo "$(date +%s) rc=$?"'],
            capture_output=True, text=True, check=True).stdout
        self.assertTrue(out.strip().endswith("rc=0"), out)


class Catches(unittest.TestCase):
    def test_adr2_9_pattern(self):
        self.assertEqual(lines('job\necho "$(date \'+%F %T\') done rc=$?" >> run.log\n'), [2])

    def test_backtick_substitution(self):
        self.assertEqual(lines('job\necho "`date` rc=$?"\n'), [2])

    def test_capture_after_echo(self):
        self.assertEqual(lines('job\necho "job finished"\nrc=$?\n'), [3])

    def test_capture_after_echo_same_line(self):
        self.assertEqual(lines('job; echo done; rc=$?\n'), [1])

    def test_capture_after_printf(self):
        self.assertEqual(lines('job\nprintf "%s\\n" x\nrc=$?\n'), [3])

    def test_substitution_before_in_assignment(self):
        self.assertEqual(lines('job\nmsg="$(date) rc=$?"\n'), [2])

    def test_braced_form(self):
        self.assertEqual(lines('job\necho "$(date) ${?}"\n'), [2])

    def test_chain_with_substitution_after_the_operator(self):
        self.assertEqual(lines('job || echo "$(date) failed $?"\n'), [1])


class Allows(unittest.TestCase):
    def test_plain_captures(self):
        text = ("job\nrc=$?\nother\nlocal rc2=$?\nthird\nexit $?\n"
                "fourth\nreturn \"$?\"\n")
        self.assertEqual(lines(text), [])

    def test_immediate_tests(self):
        text = ("job\nif [ $? -ne 0 ]; then echo bad; fi\n"
                "job\n[[ $? == 0 ]] && echo ok\njob\ncase $? in 0) ;; esac\n")
        self.assertEqual(lines(text), [])

    def test_status_as_argument_is_fine(self):
        text = ('job\necho "label exit $? $(grep x f)"\njob\nlog "rc=$?"\n'
                'job; rcs="$rcs s1=$?"\n')
        self.assertEqual(lines(text), [])

    def test_after_printf_pipeline_is_fine(self):
        self.assertEqual(lines("printf '%s' x | python3 y.py\ncase $? in 0) ;; esac\n"), [])

    def test_status_inside_substitution_is_fine(self):
        # the substitution inherits $?: confirmed in bash, 26 Dec
        self.assertEqual(lines('job\nS=$([ $? -eq 0 ] && echo C || echo F)\n'), [])

    def test_new_statement_inside_substitution_is_fine(self):
        self.assertEqual(lines('G=$(bash -c "$(block x)" 2>&1; echo "rc=$?")\n'), [])

    def test_arithmetic_is_not_a_command(self):
        self.assertEqual(lines('job\necho "$((1+2)) rc=$?"\n'), [])

    def test_check_helper_after_substitution(self):
        # the Paper 1 evidence-package pattern: chk always got 0
        self.assertEqual(lines('diff a b\nchk "same under $($PY2 --version 2>&1)" $?\n'), [2])

    def test_chain_right_after_operator(self):
        self.assertEqual(lines('job || echo "failed rc=$?"\n'), [])

    def test_capture_then_log(self):
        self.assertEqual(lines('job\nrc=$?\necho "$(date) rc=$rc"\n'), [])

    def test_single_quoted_is_literal(self):
        self.assertEqual(lines("awk '{print \"$?\"}' f\n"), [])

    def test_comment_is_ignored(self):
        self.assertEqual(lines('# echo "$(date) rc=$?"\njob\n'), [])

    def test_waiver(self):
        self.assertEqual(lines('echo "$(date) rc=$?"  # rc-ok: rc of date wanted\n'), [])


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _write(self, rel, text):
        p = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(text)
        return p

    def _run(self, *paths):
        return subprocess.run([sys.executable, SCRIPT, *paths], capture_output=True, text=True)

    def test_dir_scan_finds_sh_and_shebang_files_and_skips_dot_claude(self):
        self._write("a.sh", 'job\necho "$(date) rc=$?"\n')
        self._write("bin/wrapper", '#!/bin/bash\njob\necho "$(date) rc=$?"\n')
        self._write("notes.txt", 'echo "$(date) rc=$?"\n')
        self._write(".claude/refs/x.sh", 'echo "$(date) rc=$?"\n')
        r = self._run(self.tmp)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("a.sh:2:", r.stdout)
        self.assertIn("wrapper:3:", r.stdout)
        self.assertNotIn("notes.txt", r.stdout)
        self.assertNotIn(".claude", r.stdout)

    def test_clean_exit_zero(self):
        self._write("ok.sh", "job\nrc=$?\n")
        r = self._run(self.tmp)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_unreadable_path_is_exit_two(self):
        r = self._run(os.path.join(self.tmp, "missing.sh"))
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
