"""RC2 regression tests for A1 (safe output dirs), A7 (strict JSON), and A8 (safe JSONL append)."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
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
    loads_strict_json,
)
from transfer_restriction_reconstruction.adapters import get_resource_root, load_position_input_json  # noqa: E402
from transfer_restriction_reconstruction.finality import evaluate_finality  # noqa: E402
from transfer_restriction_reconstruction.omnibus import evaluate_omnibus  # noqa: E402
from transfer_restriction_reconstruction.records import load_jsonl_history  # noqa: E402
from transfer_restriction_reconstruction.schema_validation import load_schema  # noqa: E402

EXPLAIN = ROOT / "explain.py"
REPRODUCE = ROOT / "reproduce.py"
VERIFY_ALL = ROOT / "verify_all.py"
EVM_RUNNER = ROOT / "evm_crosscheck" / "run_evm_crosscheck.py"
EXAMPLES = ROOT / "examples"


def _run(cmd, cwd: Path):
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, timeout=60)


class TestRC2SafetyAndIO(unittest.TestCase):
    # --- A1: Non-destructive output directory protection ---
    def test_a1_refuses_nonempty_dir_with_sentinel_and_same_name_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "user_out"
            out.mkdir()
            sentinel = out / "important_user_file.txt"
            sentinel_bytes = b"KEEP_ME_BYTE_FOR_BYTE\n"
            sentinel.write_bytes(sentinel_bytes)

            p = _run([sys.executable, str(REPRODUCE), "--no-tests", "--out-dir", str(out)], Path(td))
            self.assertNotEqual(p.returncode, 0)
            self.assertTrue(sentinel.exists())
            self.assertEqual(sentinel.read_bytes(), sentinel_bytes)

            # Same-name result file inside existing dir
            biz = out / "business"
            biz.mkdir()
            same = biz / "actual.csv"
            same_bytes = b"user,csv\n99,100\n"
            same.write_bytes(same_bytes)
            p2 = _run([sys.executable, str(VERIFY_ALL), "--out-dir", str(out)], Path(td))
            self.assertNotEqual(p2.returncode, 0)
            self.assertEqual(same.read_bytes(), same_bytes)
            self.assertEqual(sentinel.read_bytes(), sentinel_bytes)

            # --create-run-subdir succeeds without touching sentinel
            p3 = _run(
                [sys.executable, str(REPRODUCE), "--no-tests", "--out-dir", str(out), "--create-run-subdir"],
                Path(td),
            )
            self.assertEqual(p3.returncode, 0, p3.stderr)
            self.assertEqual(sentinel.read_bytes(), sentinel_bytes)
            subdirs = [d for d in out.iterdir() if d.is_dir() and d.name.startswith("run_")]
            self.assertEqual(len(subdirs), 1)
            self.assertTrue((subdirs[0] / "business" / "actual.csv").is_file())

            # Repeated run with --create-run-subdir creates a second isolated run dir
            p4 = _run(
                [sys.executable, str(REPRODUCE), "--no-tests", "--out-dir", str(out), "--create-run-subdir"],
                Path(td),
            )
            self.assertEqual(p4.returncode, 0, p4.stderr)
            subdirs2 = [d for d in out.iterdir() if d.is_dir() and d.name.startswith("run_")]
            self.assertEqual(len(subdirs2), 2)
            self.assertEqual(sentinel.read_bytes(), sentinel_bytes)

    def test_a1_default_results_symlink_source_dir_and_savedir_protected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Symlink out-dir rejected
            real_target = base / "real_target"
            real_target.mkdir()
            s = real_target / "sentinel.txt"
            s.write_bytes(b"SAFE\n")
            sym = base / "sym_out"
            sym.symlink_to(real_target)
            p_sym = _run([sys.executable, str(REPRODUCE), "--no-tests", "--out-dir", str(sym)], base)
            self.assertNotEqual(p_sym.returncode, 0)
            self.assertEqual(s.read_bytes(), b"SAFE\n")

            # Output dir inside protected source subdirectory rejected
            p_src = _run([sys.executable, str(REPRODUCE), "--no-tests", "--out-dir", str(ROOT / "src" / "bad_out")], base)
            self.assertNotEqual(p_src.returncode, 0)
            self.assertFalse((ROOT / "src" / "bad_out").exists())

            # Existing non-empty default results/ in disposable source copy rejected
            copy_dir = base / "src_copy"
            shutil.copytree(ROOT, copy_dir, ignore=shutil.ignore_patterns(".git", "__pycache__", "results"))
            def_res = copy_dir / "results"
            def_res.mkdir()
            def_sent = def_res / "prior_sentinel.txt"
            def_sent.write_bytes(b"DEFAULT_RESULTS_SENTINEL\n")
            p_def = _run([sys.executable, str(copy_dir / "reproduce.py"), "--no-tests"], copy_dir)
            self.assertNotEqual(p_def.returncode, 0)
            self.assertEqual(def_sent.read_bytes(), b"DEFAULT_RESULTS_SENTINEL\n")

            # --save-dir refuses existing files and non-empty dir
            save_d = base / "save_here"
            save_d.mkdir()
            rep_sent = save_d / "report.json"
            rep_sent.write_bytes(b'{"sentinel": true}\n')
            p_sd = _run(
                [sys.executable, str(EXPLAIN), "--case", "SEC-06C", "--close", "0", "--as-of", "100", "--save-dir", str(save_d)],
                base,
            )
            self.assertEqual(p_sd.returncode, 2)
            self.assertEqual(rep_sent.read_bytes(), b'{"sentinel": true}\n')

            # EVM runner refuses non-empty out-dir and leaves sentinel intact even on error
            evm_out = base / "evm_existing"
            evm_out.mkdir()
            evm_sent = evm_out / "keep.txt"
            evm_sent.write_bytes(b"EVM_SENTINEL\n")
            p_evm = _run(
                [
                    sys.executable, str(EVM_RUNNER),
                    "--p1-dir", str(base / "no_p1"), "--p2-dir", str(base / "no_p2"),
                    "--actual-csv", str(base / "no_a.csv"), "--control-csv", str(base / "no_c.csv"),
                    "--out-dir", str(evm_out),
                ],
                base,
            )
            self.assertNotEqual(p_evm.returncode, 0)
            self.assertEqual(evm_sent.read_bytes(), b"EVM_SENTINEL\n")

    def test_a1_verify_all_exception_preserves_sentinel_outside_and_inside(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            existing = base / "existing_verify"
            existing.mkdir()
            sent = existing / "do_not_touch.dat"
            sent.write_bytes(b"\x00\x01\x02KEEP")
            # Invalid p1-dir on fresh dir fails cleanly; existing dir untouched
            p = _run([sys.executable, str(VERIFY_ALL), "--out-dir", str(existing)], base)
            self.assertNotEqual(p.returncode, 0)
            self.assertEqual(sent.read_bytes(), b"\x00\x01\x02KEEP")

    # --- A7: Strict duplicate JSON key & non-finite number rejection ---
    def test_a7_rejects_duplicate_keys_everywhere_and_nonfinite_constants(self) -> None:
        bad_payloads = [
            ("top_level_dup", '{"schema_version":"1.0","position_id":"P","asset_id":"A","custody_ref":"W","initial_balance":5,"initial_balance":100,"events":[],"coverage":[{"through_tick":0,"observed_tick":10,"complete":true}]}'),
            ("event_dup", '{"schema_version":"1.0","position_id":"P","asset_id":"A","custody_ref":"W","initial_balance":100,"events":[{"event_id":1,"restriction_id":"R","event_type":"hold_on","effective_tick":-5,"observed_tick":-1,"amount":10,"amount":50}],"coverage":[{"through_tick":0,"observed_tick":10,"complete":true}]}'),
            ("coverage_dup", '{"schema_version":"1.0","position_id":"P","asset_id":"A","custody_ref":"W","initial_balance":100,"events":[],"coverage":[{"through_tick":0,"observed_tick":10,"complete":false,"complete":true}]}'),
            ("cust_bal_dup", '{"schema_version":"1.0","position_id":"P","asset_id":"A","custody_ref":"W","initial_balance":100,"customer_balances":{"C1":50,"C1":100},"events":[],"coverage":[{"through_tick":0,"observed_tick":10,"complete":true}]}'),
            ("snapshot_dup", '{"schema_version":"1.0","position_id":"P","asset_id":"A","custody_ref":"W","initial_balance":100,"events":[],"coverage":[{"through_tick":0,"observed_tick":10,"complete":true}],"snapshots":[{"at_tick":10,"observed_tick":10,"balance":100,"transfer_capacity":50,"transfer_capacity":100,"source":"s"}]}'),
            ("nan_value", '{"schema_version":"1.0","position_id":"P","asset_id":"A","custody_ref":"W","initial_balance":NaN,"events":[],"coverage":[]}'),
            ("inf_value", '{"schema_version":"1.0","position_id":"P","asset_id":"A","custody_ref":"W","initial_balance":Infinity,"events":[],"coverage":[]}'),
            ("bool_as_qty", '{"schema_version":"1.0","position_id":"P","asset_id":"A","custody_ref":"W","initial_balance":true,"events":[],"coverage":[{"through_tick":0,"observed_tick":10,"complete":true}]}'),
            ("float_tick", '{"schema_version":"1.0","position_id":"P","asset_id":"A","custody_ref":"W","initial_balance":100,"events":[{"event_id":1,"restriction_id":"R","event_type":"block_out","effective_tick":1.5,"observed_tick":2,"amount":null}],"coverage":[{"through_tick":0,"observed_tick":10,"complete":true}]}'),
        ]
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for label, raw in bad_payloads:
                fp = base / f"{label}.json"
                hp = base / f"{label}_hist.jsonl"
                fp.write_text(raw, encoding="utf-8")
                p = _run(
                    [sys.executable, str(EXPLAIN), "--input", str(fp), "--close", "0", "--as-of", "10", "--history-file", str(hp), "--format", "json"],
                    base,
                )
                self.assertEqual(p.returncode, 2, f"{label}: expected exit 2, got {p.returncode}, stdout={p.stdout}")
                self.assertEqual(p.stdout, "", f"{label}: must emit no valid business output on error")
                self.assertFalse(hp.exists(), f"{label}: must not create/append history on error")

            # Duplicate key in omnibus / finality JSON
            ext_bad = base / "ext_dup.json"
            ext_bad.write_text('{"cases":[],"cases":[]}', encoding="utf-8")
            with self.assertRaises(InputContractError):
                evaluate_omnibus(ext_bad)
            with self.assertRaises(InputContractError):
                evaluate_finality(ext_bad)

            # Duplicate key in --prior-record and JSONL history
            dup_rec = base / "dup_prior.json"
            dup_rec.write_text('{"schema_version":"2.0","schema_version":"2.0"}', encoding="utf-8")
            p_pr = _run(
                [sys.executable, str(EXPLAIN), "--input", str(EXAMPLES / "custom-position.json"), "--close", "10", "--as-of", "45", "--prior-record", str(dup_rec), "--format", "json"],
                base,
            )
            self.assertEqual(p_pr.returncode, 2)
            dup_jsonl = base / "dup_hist.jsonl"
            dup_jsonl.write_text('{"schema_version":"2.0","schema_version":"2.0"}\n', encoding="utf-8")
            with self.assertRaises(InputContractError):
                load_jsonl_history(dup_jsonl)
            with self.assertRaises(InputContractError):
                loads_strict_json('{"a":{"b":1,"b":2}}', context="nested")

    # --- A8: Safe JSONL append preserving exact bytes across all line-ending/failure cases ---
    def _emit_record(self, base: Path, as_of: int, rid: str, subdir: str, prior: Path | None = None) -> dict:
        sd = base / subdir
        cmd = [
            sys.executable, str(EXPLAIN),
            "--input", str(EXAMPLES / "custom-position.json"),
            "--close", "10", "--as-of", str(as_of),
            "--record-id", rid, "--emit-exception-record", "--save-dir", str(sd), "--format", "json",
        ]
        if prior is not None:
            cmd.extend(["--prior-record", str(prior)])
        p = _run(cmd, base)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads((sd / "exception_record.json").read_text(encoding="utf-8"))

    def test_a8_jsonl_append_empty_lf_no_newline_crlf_multistep_idempotent_conflict(self) -> None:
        schema = load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rec30 = self._emit_record(base, 30, "EX-T-30", "s30")
            rec45 = self._emit_record(base, 45, "EX-T-45", "s45", base / "s30" / "exception_record.json")
            rec50 = self._emit_record(base, 50, "EX-T-50", "s50", base / "s45" / "exception_record.json")
            rec30_json = json.dumps(rec30, sort_keys=False, ensure_ascii=False)

            # 1. Empty existing file
            h_empty = base / "empty.jsonl"
            h_empty.write_bytes(b"")
            self.assertEqual(append_exception_record(h_empty, rec30, schema), "appended")
            self.assertEqual(len(load_jsonl_history(h_empty)), 1)

            # 2. Valid record WITHOUT trailing newline (exact RC1 A8 repro!)
            h_nonl = base / "no_nl.jsonl"
            orig_bytes = rec30_json.encode("utf-8")
            h_nonl.write_bytes(orig_bytes)
            p45 = _run(
                [sys.executable, str(EXPLAIN), "--input", str(EXAMPLES / "custom-position.json"), "--close", "10", "--as-of", "45", "--history-file", str(h_nonl), "--record-id", "EX-T-45", "--format", "json"],
                base,
            )
            self.assertEqual(p45.returncode, 0, p45.stderr)
            after_bytes = h_nonl.read_bytes()
            self.assertTrue(after_bytes.startswith(orig_bytes))
            parsed = load_jsonl_history(h_nonl)
            self.assertEqual(len(parsed), 2)
            # Append 3rd record (R=50)
            self.assertEqual(append_exception_record(h_nonl, rec50, schema), "appended")
            self.assertTrue(h_nonl.read_bytes().startswith(after_bytes))
            self.assertEqual(len(load_jsonl_history(h_nonl)), 3)

            # 3. Trailing LF
            h_lf = base / "lf.jsonl"
            lf_bytes = (rec30_json + "\n").encode("utf-8")
            h_lf.write_bytes(lf_bytes)
            self.assertEqual(append_exception_record(h_lf, rec45, schema), "appended")
            self.assertTrue(h_lf.read_bytes().startswith(lf_bytes))
            self.assertEqual(len(load_jsonl_history(h_lf)), 2)

            # 4. CRLF
            h_crlf = base / "crlf.jsonl"
            crlf_bytes = (rec30_json + "\r\n").encode("utf-8")
            h_crlf.write_bytes(crlf_bytes)
            self.assertEqual(append_exception_record(h_crlf, rec45, schema), "appended")
            self.assertTrue(h_crlf.read_bytes().startswith(crlf_bytes))
            self.assertEqual(len(load_jsonl_history(h_crlf)), 2)

            # 5. Idempotency & same-tick conflict
            snap_lf = h_lf.read_bytes()
            self.assertEqual(append_exception_record(h_lf, rec45, schema), "idempotent_noop")
            self.assertEqual(h_lf.read_bytes(), snap_lf)
            rec45_conflict = json.loads(json.dumps(rec45))
            rec45_conflict["disposition_and_corrections"]["amendment_reason"] = "conflicting_reason"
            with self.assertRaises(ChainIntegrityError):
                append_exception_record(h_lf, rec45_conflict, schema)
            self.assertEqual(h_lf.read_bytes(), snap_lf)

            # 6. Corrupt existing JSONL rejected without modifying file
            h_bad = base / "corrupt.jsonl"
            bad_bytes = b"{not valid json\n"
            h_bad.write_bytes(bad_bytes)
            with self.assertRaises(InputContractError):
                append_exception_record(h_bad, rec30, schema)
            self.assertEqual(h_bad.read_bytes(), bad_bytes)

            # 7. Simulated write failure leaves original bytes untouched
            with mock.patch(
                "transfer_restriction_reconstruction.records._atomic_replace_file",
                side_effect=OSError("simulated disk full"),
            ):
                with self.assertRaises(OSError):
                    append_exception_record(h_lf, rec50, schema)
            self.assertEqual(h_lf.read_bytes(), snap_lf)
            self.assertEqual([p.name for p in base.glob(".lf.jsonl.tmp_*")], [])

            # 8. Lock contention rejected cleanly
            lock_p = base / ".lf.jsonl.lock"
            fd = os.open(str(lock_p), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(ChainIntegrityError):
                    append_exception_record(h_lf, rec50, schema)
                self.assertEqual(h_lf.read_bytes(), snap_lf)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
                lock_p.unlink()


if __name__ == "__main__":
    unittest.main()
