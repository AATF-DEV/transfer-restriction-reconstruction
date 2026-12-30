"""RC3 permanent regression tests for D7 (exact full-ID required-test matching & callback tracking)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from transfer_restriction_reconstruction.errors import VerificationError  # noqa: E402
from transfer_restriction_reconstruction.runner import (  # noqa: E402
    _discover_and_run_tests,
    load_required_tests_manifest,
)


def _write_manifest(path: Path, modules: list[str], test_ids: list[str], *, min_fuzz: int = 0) -> None:
    payload = {
        "manifest_schema_version": "1.0",
        "project_version": "0.1.0",
        "required_modules": modules,
        "required_test_ids": test_ids,
        "min_fuzz_histories": min_fuzz,
        "required_fuzz_seed": 20261229,
    }
    if min_fuzz == 0:
        # load_required_tests_manifest enforces >=1; write min_fuzz=1 directly for schema checks
        payload["min_fuzz_histories"] = 1
    path.write_text(json.dumps(payload), encoding="utf-8")


def _isolated_discover(
    tdir: Path,
    *,
    required_test_names: tuple[str, ...] = (),
    required_manifest_path: Path | None = None,
    enforce_manifest: bool = True,
):
    """Run _discover_and_run_tests cleanly on disposable dirs reusing synthetic module names."""
    import importlib

    ephemeral_mods = ("test_alpha", "test_beta", "test_other")
    saved = {m: sys.modules.pop(m, None) for m in ephemeral_mods}
    importlib.invalidate_caches()
    try:
        return _discover_and_run_tests(
            tdir,
            required_test_names=required_test_names,
            required_manifest_path=required_manifest_path,
            enforce_manifest=enforce_manifest,
        )
    finally:
        for m in ephemeral_mods:
            sys.modules.pop(m, None)
            if saved[m] is not None:
                sys.modules[m] = saved[m]
        importlib.invalidate_caches()


class TestRC3InventoryIntegrity(unittest.TestCase):
    def test_d7_exact_id_rejects_placeholder_prefix_suffix_other_class_and_other_module(self) -> None:
        req_id = "test_alpha.TestAlpha.test_core_check"
        cases = {
            "deleted_module": ("test_beta.py", "class TestAlpha(unittest.TestCase):\n    def test_core_check(self): pass\n"),
            "deleted_method": ("test_alpha.py", "class TestAlpha(unittest.TestCase):\n    def test_other(self): pass\n"),
            "suffix_rename": ("test_alpha.py", "class TestAlpha(unittest.TestCase):\n    def test_core_check_placeholder(self): pass\n"),
            "prefix_rename": ("test_alpha.py", "class TestAlpha(unittest.TestCase):\n    def test_x_test_core_check(self): pass\n"),
            "other_class": ("test_alpha.py", "class TestOther(unittest.TestCase):\n    def test_core_check(self): pass\n"),
            "other_module": ("test_other.py", "class TestAlpha(unittest.TestCase):\n    def test_core_check(self): pass\n"),
        }
        for label, (fname, body) in cases.items():
            with tempfile.TemporaryDirectory() as td:
                tdir = Path(td)
                (tdir / fname).write_text("import unittest\n" + body, encoding="utf-8")
                _res, _out, problems, _fuzz, inv = _isolated_discover(
                    tdir,
                    required_test_names=(req_id,),
                    enforce_manifest=False,
                )
                self.assertIn(f"MISSING_REQUIRED_TEST:{req_id}", problems, f"{label}: {problems}")
                self.assertIn(req_id, inv["missing_test_ids"], label)
                self.assertNotIn(req_id, inv["passed_test_ids"], label)

    def test_d7_skips_import_errors_manifest_validation_and_fuzz_shortfall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # 1. Skipped required test
            sdir = base / "skip"
            sdir.mkdir()
            (sdir / "test_alpha.py").write_text(
                "import unittest\nclass TestAlpha(unittest.TestCase):\n    @unittest.skip('skip')\n    def test_core_check(self): pass\n",
                encoding="utf-8",
            )
            _, _, probs, _, inv = _isolated_discover(
                sdir, required_test_names=("test_alpha.TestAlpha.test_core_check",), enforce_manifest=False
            )
            self.assertTrue(any(p.startswith("SKIPPED_TESTS:") for p in probs))
            self.assertIn("test_alpha.TestAlpha.test_core_check", inv["not_passed_test_ids"])

            # 2. Import error in module
            idir = base / "imp"
            idir.mkdir()
            (idir / "test_alpha.py").write_text("import nonexistent_module_xyz\n", encoding="utf-8")
            _, _, iprobs, _, iinv = _isolated_discover(
                idir, required_test_names=("test_alpha.TestAlpha.test_core_check",), enforce_manifest=False
            )
            self.assertTrue(any(p.startswith("TEST_LOAD_ERROR:") for p in iprobs))
            self.assertTrue(iinv["load_errors"])

            # 3. Empty manifest, missing fields, duplicate IDs rejected by load_required_tests_manifest
            m_empty = base / "empty.json"
            m_empty.write_text("{}", encoding="utf-8")
            with self.assertRaises(VerificationError):
                load_required_tests_manifest(m_empty)

            m_miss = base / "miss.json"
            m_miss.write_text(json.dumps({"required_modules": ["a"], "required_test_ids": ["a.B.test_c"]}), encoding="utf-8")
            with self.assertRaises(VerificationError):
                load_required_tests_manifest(m_miss)

            m_dup = base / "dup.json"
            _write_manifest(m_dup, ["test_alpha"], ["test_alpha.TestAlpha.test_x", "test_alpha.TestAlpha.test_x"])
            with self.assertRaises(VerificationError):
                load_required_tests_manifest(m_dup)

            # 4. Insufficient fuzz histories rejected via real manifest
            fdir = base / "fuzz"
            fdir.mkdir()
            (fdir / "test_alpha.py").write_text(
                "import unittest\nclass TestAlpha(unittest.TestCase):\n    def test_core_check(self): pass\n",
                encoding="utf-8",
            )
            m_fuzz = fdir / "required_tests.json"
            _write_manifest(m_fuzz, ["test_alpha"], ["test_alpha.TestAlpha.test_core_check"], min_fuzz=10)
            _, _, fprobs, _, _ = _isolated_discover(fdir, required_manifest_path=m_fuzz, enforce_manifest=True)
            self.assertTrue(any(p.startswith("INSUFFICIENT_FUZZ_HISTORIES:") for p in fprobs), fprobs)

            # 5. Discovered-but-not-executed required test caught via callback tracking!
            edir = base / "not_exec"
            edir.mkdir()
            (edir / "test_alpha.py").write_text(
                "import unittest\nclass TestAlpha(unittest.TestCase):\n    def test_core_check(self): pass\n",
                encoding="utf-8",
            )
            with mock.patch("unittest.TextTestRunner.run") as fake_run:
                fake_res = mock.MagicMock()
                fake_res.testsRun = 0
                fake_res.executed_ids = []
                fake_res.passed_ids = []
                fake_res.failed_only_ids = []
                fake_res.error_ids = []
                fake_res.skipped_only_ids = []
                fake_res.expected_failure_ids = []
                fake_res.unexpected_success_ids = []
                fake_run.return_value = fake_res
                _, _, eprobs, _, einv = _isolated_discover(
                    edir, required_test_names=("test_alpha.TestAlpha.test_core_check",), enforce_manifest=False
                )
            self.assertIn("REQUIRED_TEST_NOT_EXECUTED:test_alpha.TestAlpha.test_core_check", eprobs)
            self.assertIn("test_alpha.TestAlpha.test_core_check", einv["not_executed_test_ids"])

            # 6. Passing test with extra unrelated passing test passes cleanly only when exact ID exists
            pdir = base / "ok"
            pdir.mkdir()
            (pdir / "test_alpha.py").write_text(
                "import unittest\nclass TestAlpha(unittest.TestCase):\n    def test_core_check(self): pass\n    def test_extra(self): pass\n",
                encoding="utf-8",
            )
            _, _, ok_probs, _, ok_inv = _isolated_discover(
                pdir, required_test_names=("test_alpha.TestAlpha.test_core_check",), enforce_manifest=False
            )
            self.assertEqual(ok_probs, [])
            self.assertIn("test_alpha.TestAlpha.test_core_check", ok_inv["passed_test_ids"])


if __name__ == "__main__":
    unittest.main()
