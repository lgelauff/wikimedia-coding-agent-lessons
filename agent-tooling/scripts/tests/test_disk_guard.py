"""Tests for disk_guard.py. Run: python3 -m unittest agent-tooling.scripts.tests.test_disk_guard"""
import importlib.util
import os
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("dg", os.path.join(HERE, "..", "disk_guard.py"))
dg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dg)
GIB = dg.GIB


class T(unittest.TestCase):
    def test_parse_swap(self):
        s = "vm.swapusage: total = 14336.00M  used = 13180.81M  free = 1155.19M  (encrypted)"
        self.assertAlmostEqual(dg.parse_swap_used(s) / GIB, 12.87, places=1)
        self.assertEqual(dg.parse_swap_used("total = 2.00G  used = 1.50G  free = 0.5G"), int(1.5 * GIB))
        with self.assertRaises(ValueError):
            dg.parse_swap_used("garbage")

    def test_thresholds(self):
        self.assertEqual(dg.problems(25 * GIB, 2 * GIB), [])
        self.assertEqual(len(dg.problems(19 * GIB, 2 * GIB)), 1)      # 2026-12-15 low-disk case
        self.assertEqual(len(dg.problems(25 * GIB, 9 * GIB)), 1)
        self.assertEqual(len(dg.problems(0.6 * GIB, 14 * GIB)), 2)
        self.assertEqual(dg.problems(20 * GIB, 8 * GIB), [])           # exactly at the line is fine

    def test_main_exit_codes_and_log(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "sub", "g.log")
            with mock.patch.object(dg, "read_system", return_value=(5 * GIB, 13 * GIB)):
                self.assertEqual(dg.main(["--log", log]), 1)
            self.assertEqual(len(open(log).read().splitlines()), 2)
            with mock.patch.object(dg, "read_system", return_value=(50 * GIB, GIB)):
                self.assertEqual(dg.main(["--log", log]), 0)
            self.assertEqual(len(open(log).read().splitlines()), 2)     # nothing appended when fine
            with mock.patch.object(dg, "read_system", side_effect=ValueError("x")):
                self.assertEqual(dg.main(["--log", log]), 2)


if __name__ == "__main__":
    unittest.main()
