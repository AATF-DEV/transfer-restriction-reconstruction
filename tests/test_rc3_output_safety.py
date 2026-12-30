"""RC3 permanent regression tests for D1 (persistent lock file lifecycle) and D6 (full-path symlink checks)."""

from __future__ import annotations

import concurrent.futures
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from transfer_restriction_reconstruction import (  # noqa: E402
    ChainIntegrityError,
    InputContractError,
    append_exception_record,
    build_exception_record,
    reconstruct_position,
)
from transfer_restriction_reconstruction.adapters import get_resource_root, load_position_input_json  # noqa: E402
from transfer_restriction_reconstruction.fs_safety import prepare_safe_output_dir, prepare_safe_save_dir  # noqa: E402
from transfer_restriction_reconstruction.records import load_jsonl_history  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402

EXPLAIN = ROOT / "explain.py"
REPRODUCE = ROOT / "reproduce.py"
VERIFY_ALL = ROOT / "verify_all.py"
EVM_RUNNER = ROOT / "evm_crosscheck" / "run_evm_crosscheck.py"
CUSTOM = ROOT / "examples" / "custom-position.json"
SCHEMA = load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")


def _cli(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=60)


class TestRC3OutputSafety(unittest.TestCase):
    # --- D1: Persistent lock file lifecycle ---
    def test_d1_preserves_preexisting_lock_files_and_handles_all_lock_states(self) -> None:
        pos, bundle, _ = load_position_input_json(CUSTOM)
        r30 = reconstruct_position(pos, 10, 30, bundle)
        rec30 = build_exception_record(r30, record_id="EX-D1-30")
        r45 = reconstruct_position(pos, 10, 45, bundle, prior_record=rec30)
        rec45 = build_exception_record(r45, record_id="EX-D1-45", prior_record=rec30)
        r50 = reconstruct_position(pos, 10, 50, bundle, prior_record=rec45)
        rec50 = build_exception_record(r50, record_id="EX-D1-50", prior_record=rec45)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # 1. Pre-existing lock file with sentinel content (exact RC2 D1 repro!)
            hp = base / "history.jsonl"
            lock_p = base / ".history.jsonl.lock"
            sentinel = b"KEEP existing sentinel"
            lock_p.write_bytes(sentinel)
            p30 = _cli([
                sys.executable, str(EXPLAIN), "--input", str(CUSTOM), "--close", "10", "--as-of", "30",
                "--format", "json", "--history-file", str(hp), "--record-id", "EX-D1-30",
            ], base)
            self.assertEqual(p30.returncode, 0, p30.stderr)
            self.assertTrue(lock_p.exists())
            self.assertEqual(lock_p.read_bytes(), sentinel)

            # Subsequent append, idempotent re-run, and simulated write failure all preserve lock sentinel!
            self.assertEqual(append_exception_record(hp, rec45, SCHEMA), "appended")
            self.assertEqual(lock_p.read_bytes(), sentinel)
            self.assertEqual(append_exception_record(hp, rec45, SCHEMA), "idempotent_noop")
            self.assertEqual(lock_p.read_bytes(), sentinel)
            with mock.patch("transfer_restriction_reconstruction.records._atomic_replace_file", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    append_exception_record(hp, rec50, SCHEMA)
            self.assertEqual(lock_p.read_bytes(), sentinel)

            # Lock still usable after failure
            self.assertEqual(append_exception_record(hp, rec50, SCHEMA), "appended")
            self.assertEqual(lock_p.read_bytes(), sentinel)
            self.assertEqual(len(load_jsonl_history(hp)), 3)

            # 2. Pre-existing empty lock file preserved
            hp_empty = base / "empty_lock.jsonl"
            lp_empty = base / ".empty_lock.jsonl.lock"
            lp_empty.write_bytes(b"")
            append_exception_record(hp_empty, rec30, SCHEMA)
            self.assertTrue(lp_empty.exists())
            self.assertEqual(lp_empty.read_bytes(), b"")

            # 3. Lock held by another handle rejected cleanly without touching sentinel
            fd = os.open(str(lock_p), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(ChainIntegrityError):
                    append_exception_record(hp, rec50, SCHEMA)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            self.assertEqual(lock_p.read_bytes(), sentinel)

            # 4. Symlink lock file rejected
            hp_sym = base / "sym_lock.jsonl"
            lp_sym = base / ".sym_lock.jsonl.lock"
            lp_sym.symlink_to(lock_p)
            with self.assertRaises(InputContractError):
                append_exception_record(hp_sym, rec30, SCHEMA)
            self.assertEqual(lock_p.read_bytes(), sentinel)

            # 5. Concurrent subprocess race: no corrupt JSONL, no lost/duplicate valid records
            hp_race = base / "race.jsonl"
            def _worker(_idx: int) -> int:
                return _cli([
                    sys.executable, str(EXPLAIN), "--input", str(CUSTOM), "--close", "10", "--as-of", "30",
                    "--format", "json", "--history-file", str(hp_race), "--record-id", "EX-RACE-30",
                ], base).returncode

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                codes = list(pool.map(_worker, range(6)))
            self.assertIn(0, codes)
            parsed = load_jsonl_history(hp_race)
            self.assertEqual(len(parsed), 1)

    # --- D6: Full-path symlink ancestor protection ---
    def test_d6_rejects_symlinks_at_every_level_across_all_entrypoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            real = base / "real"
            real.mkdir()
            alias = base / "alias"
            alias.symlink_to(real)
            dangling = base / "dangling"
            dangling.symlink_to(base / "does_not_exist")

            # 1. Exact RC2 D6 repro: 2+-level ancestor symlink alias/child/out
            p_sd = _cli([
                sys.executable, str(EXPLAIN), "--case", "SEC-06C", "--close", "0", "--as-of", "100",
                "--format", "json", "--save-dir", str(alias / "child" / "out"),
            ], base)
            self.assertEqual(p_sd.returncode, 2)
            self.assertFalse((real / "child").exists())

            # 2. Relative ancestor symlink and '..' traversal through symlink
            p_rel = _cli([
                sys.executable, str(EXPLAIN), "--case", "SEC-06C", "--close", "0", "--as-of", "100",
                "--format", "json", "--save-dir", "alias/child/out",
            ], base)
            self.assertEqual(p_rel.returncode, 2)
            self.assertFalse((real / "child").exists())

            p_dotdot = _cli([
                sys.executable, str(EXPLAIN), "--case", "SEC-06C", "--close", "0", "--as-of", "100",
                "--format", "json", "--save-dir", str(alias / "child" / ".." / "out"),
            ], base)
            self.assertEqual(p_dotdot.returncode, 2)
            self.assertFalse((real / "out").exists())

            # 3. Direct symlink, parent symlink, dangling symlink
            for target in (alias, alias / "sub", dangling, dangling / "sub"):
                with self.assertRaises(InputContractError):
                    prepare_safe_output_dir(target)
                with self.assertRaises(InputContractError):
                    prepare_safe_save_dir(target, ["report.json"])

            # 4. --history-file under ancestor symlink
            p_hf = _cli([
                sys.executable, str(EXPLAIN), "--input", str(CUSTOM), "--close", "10", "--as-of", "30",
                "--format", "json", "--history-file", str(alias / "nested" / "history.jsonl"),
            ], base)
            self.assertEqual(p_hf.returncode, 2)
            self.assertFalse((real / "nested").exists())

            # 5. reproduce.py, verify_all.py, and EVM runner reject ancestor symlinks
            for script, extra in [
                (REPRODUCE, ["--no-tests", "--out-dir", str(alias / "r" / "out")]),
                (VERIFY_ALL, ["--out-dir", str(alias / "v" / "out")]),
                (EVM_RUNNER, [
                    "--p1-dir", str(base / "no_p1"), "--p2-dir", str(base / "no_p2"),
                    "--actual-csv", str(base / "a.csv"), "--control-csv", str(base / "c.csv"),
                    "--out-dir", str(alias / "e" / "out"),
                ]),
            ]:
                p = _cli([sys.executable, str(script), *extra], base)
                self.assertNotEqual(p.returncode, 0, f"{script.name} allowed ancestor symlink")
            self.assertEqual(list(real.iterdir()), [])

            # 6. Normal fresh multi-level directory and empty existing directory succeed
            normal_out = base / "normal" / "nested" / "out"
            prepared = prepare_safe_output_dir(normal_out)
            self.assertTrue(prepared.is_dir())
            reused = prepare_safe_output_dir(normal_out)
            self.assertEqual(reused, prepared)


if __name__ == "__main__":
    unittest.main()
