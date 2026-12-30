"""CLI entrypoints for explain and reproduce (pure stdlib, CWD-independent)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__
from .adapters import (
    get_resource_root,
    load_coverage_assertions_csv,
    load_events_csv,
    load_named_case,
    load_position_input_json,
)
from .errors import ChainIntegrityError, InputContractError, TRRError
from .explain_text import format_text_report
from .fs_safety import (
    assert_safe_file_path,
    prepare_safe_output_dir,
    prepare_safe_save_dir,
    write_new_file_exclusively,
)
from .reconstruct import reconstruct_position
from .records import (
    append_exception_record,
    append_exception_record_with_result,
    build_exception_record,
    load_jsonl_history,
    validate_record_semantics,
    validate_record_set,
)
from .runner import run_reproduction
from .schema_validation import assert_structural_valid, load_schema
from .strict_json import load_strict_json_file
from .types import (
    VALID_FINALITY_POLICIES,
    CoverageAssertion,
    EvidenceBundle,
    PositionSpec,
    parse_strict_int_str,
    position_scope_key,
    record_scope_key,
    require_int,
)


def _parse_int_arg(raw: str) -> int:
    return parse_strict_int_str(raw, "cli integer argument")


def _load_csv_position_input(
    events_path: Path,
    *,
    coverage_path: Optional[Path],
    position_id: Optional[str],
    initial_balance: int,
    finality_policy: str = "event_driven",
) -> tuple[PositionSpec, EvidenceBundle]:
    """Load CSV events + authentic coverage CSV strictly WITHOUT reading query close_at or as_of (A5)."""
    cov_format: Optional[str] = None
    cov_assertions_map: Dict[str, tuple[tuple[CoverageAssertion, ...], tuple[CoverageAssertion, ...]]] = {}
    if coverage_path is not None:
        cov_format, cov_assertions_map = load_coverage_assertions_csv(coverage_path)

    # Pass case-ID membership map only when legacy fixed-clock CSV is used (matches legacy loader contract)
    grouped = load_events_csv(events_path, cov_assertions_map if cov_format == "legacy_fixed_clock" else None)
    if position_id is None:
        if len(grouped) != 1:
            raise InputContractError(
                f"CSV contains {len(grouped)} case IDs ({sorted(grouped)}); specify --position-id"
            )
        cid = next(iter(grouped))
    else:
        cid = position_id
        if cid not in grouped:
            raise InputContractError(f"Position/case {cid!r} not found in {events_path.name}")

    evs = grouped[cid]
    hist_assertions, fin_assertions = cov_assertions_map.get(cid, ((), ()))

    position = PositionSpec(
        position_id=f"POS-{cid}" if not cid.startswith("POS-") else cid,
        asset_id="SYNTH",
        custody_ref=f"LOC-{cid}",
        wallet_address=f"W-{cid}",
        network="synthetic-evm",
        timezone="UTC (abstract tick)",
        initial_balance=initial_balance,
    )
    bundle = EvidenceBundle(
        events=tuple(evs),
        coverage=hist_assertions,
        finality_assertions=fin_assertions,
        snapshots=(),
        source_label=events_path.name,
        source_type="external_csv_input",
        finality_policy=finality_policy,
    )
    return position, bundle


def explain_main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="explain",
        description="Reconstruct ordinary transfer capacity at close C using only evidence visible at review tick R.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--case", help="Built-in synthetic benchmark case ID (e.g. SEC-06C, SEC-01A, SEC-07A, SEC-08B).")
    src.add_argument("--input", type=Path, help="Path to external JSON (schema_version 1.0) or CSV events file.")
    parser.add_argument("--coverage", type=Path, default=None, help="Optional coverage CSV (legacy 3-col or explicit bitemporal format).")
    parser.add_argument("--position-id", default=None, help="Case/position ID when CSV input has multiple cases.")
    parser.add_argument("--initial-balance", type=_parse_int_arg, default=100, help="Initial balance for CSV input (default: 100).")
    parser.add_argument("--close", type=_parse_int_arg, required=True, help="Target closing tick C (signed integer).")
    parser.add_argument("--as-of", type=_parse_int_arg, required=True, help="Review cutoff tick R (signed integer, must be >= C).")
    parser.add_argument("--format", choices=("json", "text"), default="text", dest="fmt", help="Output format.")
    parser.add_argument("--ordering-mode", choices=("strict", "legacy_event_id"), default=None, help="Tie-break policy for same-tick events without order_key.")
    parser.add_argument(
        "--finality-policy",
        choices=sorted(VALID_FINALITY_POLICIES),
        default=None,
        help="Optional explicit pre-committed finality policy override (never inferred from future assertions).",
    )
    parser.add_argument("--prior-record", type=Path, default=None, help="Optional JSON file containing prior linked exception record for amendment comparison.")
    parser.add_argument("--history-file", type=Path, default=None, help="Optional append-only JSONL history file for linked exception records.")
    parser.add_argument("--record-id", default=None, help="Optional explicit record_id when generating a linked exception record.")
    parser.add_argument("--save-dir", type=Path, default=None, help="Optional fresh/empty directory to write report.json / report.txt / exception_record.json.")
    parser.add_argument("--emit-exception-record", action="store_true", help="Write 7-field exception record when --save-dir is specified.")
    args = parser.parse_args(argv)

    try:
        close_at = require_int(args.close, "close")
        as_of = require_int(args.as_of, "as_of")
        if as_of < close_at:
            raise InputContractError(f"--as-of ({as_of}) cannot precede --close ({close_at})")

        if args.case is not None:
            position, bundle, _default_close = load_named_case(args.case)
            ordering_mode = args.ordering_mode or "legacy_event_id"
        else:
            from .fs_safety import _check_no_symlink_components

            _check_no_symlink_components(args.input)
            in_path = args.input.resolve()
            if not in_path.is_file():
                raise InputContractError(f"Input file not found: {in_path}")
            if in_path.suffix.lower() == ".csv":
                cov_p: Optional[Path] = None
                if args.coverage is not None:
                    _check_no_symlink_components(args.coverage)
                    cov_p = args.coverage.resolve()
                    if not cov_p.is_file():
                        raise InputContractError(f"Coverage file not found: {cov_p}")
                position, bundle = _load_csv_position_input(
                    in_path,
                    coverage_path=cov_p,
                    position_id=args.position_id,
                    initial_balance=args.initial_balance,
                    finality_policy=args.finality_policy or "event_driven",
                )
            else:
                position, bundle, _raw = load_position_input_json(in_path)
            ordering_mode = args.ordering_mode or "strict"

        effective_policy = args.finality_policy if args.finality_policy is not None else bundle.finality_policy
        rec_schema = load_schema(get_resource_root() / "schemas" / "linked_exception_record.schema.json")
        target_scope = position_scope_key(position, close_at)
        pos_cbals_by_scope = (
            {target_scope: position.customer_balances}
            if position.customer_balances is not None
            else None
        )

        # Validate --history-file and/or --prior-record uniformly (A7, A9, D2, D3, D6, F1, F2)
        history_path: Optional[Path] = None
        history_records: List[Dict[str, Any]] = []
        history_latest_prior: Optional[Dict[str, Any]] = None
        same_seq_history: List[Dict[str, Any]] = []
        if args.history_file is not None:
            history_path = assert_safe_file_path(args.history_file)
            if history_path.exists():
                history_records = load_jsonl_history(args.history_file)
                if history_records:
                    validate_record_set(
                        history_records,
                        rec_schema,
                        position_customer_balances_by_scope=pos_cbals_by_scope,
                    )
                same_seq = [
                    r
                    for r in history_records
                    if record_scope_key(r) == target_scope
                    and int(r["observation_time"]["review_tick"]) < as_of
                ]
                if same_seq:
                    same_seq_history = sorted(same_seq, key=lambda r: int(r["observation_time"]["review_tick"]))
                    history_latest_prior = same_seq_history[-1]

        prior_record: Optional[Dict[str, Any]] = None
        prior_verification_scope = "single_prior_record_only_ancestors_not_verified"
        if args.prior_record is not None:
            from .fs_safety import _check_no_symlink_components

            _check_no_symlink_components(args.prior_record)
            explicit_prior = load_strict_json_file(args.prior_record)
            if not isinstance(explicit_prior, dict):
                raise InputContractError(f"{args.prior_record.name}: prior record JSON must be an object")
            assert_structural_valid(explicit_prior, rec_schema, label="prior_record")
            validate_record_semantics(
                explicit_prior,
                position_customer_balances=position.customer_balances
                if record_scope_key(explicit_prior) == target_scope
                else None,
            )
            if history_path is not None and history_records:
                if history_latest_prior is None:
                    raise ChainIntegrityError(
                        "Explicit --prior-record supplied with non-empty --history-file, "
                        "but no earlier matching record exists in history for this 6-dimensional sequence scope."
                    )
                if json.dumps(explicit_prior, sort_keys=True) != json.dumps(history_latest_prior, sort_keys=True):
                    raise ChainIntegrityError(
                        "Explicit --prior-record does not match the latest validated record in --history-file."
                    )
                prior_verification_scope = "full_history_chain_verified"
            else:
                prior_verification_scope = "single_prior_record_only_ancestors_not_verified"
            prior_record = explicit_prior
        elif history_latest_prior is not None:
            prior_record = history_latest_prior
            prior_verification_scope = "full_history_chain_verified"

        # Validate --save-dir BEFORE writing anything (including history append) (A1, D6)
        safe_save_dir: Optional[Path] = None
        will_emit_record = bool(args.history_file is not None or args.emit_exception_record)
        if args.save_dir is not None:
            target_names = ["report.json", "report.txt"]
            if will_emit_record:
                target_names.append("exception_record.json")
            safe_save_dir = prepare_safe_save_dir(args.save_dir, target_names)

        result = reconstruct_position(
            position,
            close_at,
            as_of,
            bundle,
            prior_record=prior_record,
            ordering_mode=ordering_mode,
            finality_policy=effective_policy,
            prior_verification_scope=prior_verification_scope,
            prior_history=same_seq_history if same_seq_history else None,
        )

        # Optionally generate / append linked exception record (atomic, verified append using raw path for D6)
        ex_rec: Optional[Dict[str, Any]] = None
        if will_emit_record:
            ex_rec = build_exception_record(
                result,
                record_id=args.record_id,
                prior_record=prior_record,
            )
            if args.history_file is not None:
                append_res = append_exception_record_with_result(
                    args.history_file,
                    ex_rec,
                    rec_schema,
                    position_customer_balances_by_scope=pos_cbals_by_scope,
                )
                # F5: Export the actual effective/persisted record (exact historical entry on idempotent retry)
                ex_rec = append_res.effective_record

        json_obj = result.to_json_dict()
        json_text = json.dumps(json_obj, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
        human_text = format_text_report(result)

        if safe_save_dir is not None:
            write_new_file_exclusively(safe_save_dir / "report.json", json_text)
            write_new_file_exclusively(safe_save_dir / "report.txt", human_text)
            if ex_rec is not None:
                write_new_file_exclusively(
                    safe_save_dir / "exception_record.json",
                    json.dumps(ex_rec, indent=2, sort_keys=False, ensure_ascii=False) + "\n",
                )

        if args.fmt == "json":
            sys.stdout.write(json_text)
        else:
            sys.stdout.write(human_text)
        return 0

    except TRRError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        print(f"ERROR: invalid JSON input: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR: unexpected execution failure: {exc}", file=sys.stderr)
        return 1


def reproduce_main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="reproduce",
        description="Run reproducible offline Python benchmark, extensions, schema validation, and tests.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Fresh/empty output directory (refuses to overwrite or delete non-empty directories unless --create-run-subdir is passed).",
    )
    parser.add_argument(
        "--create-run-subdir",
        action="store_true",
        help="If --out-dir already exists and is non-empty, write into a fresh unique child directory without modifying siblings.",
    )
    parser.add_argument("--tests-dir", type=Path, default=None, help="Override unittest discovery directory.")
    parser.add_argument("--no-tests", action="store_true", help="Skip unittest discovery (for installed-wheel smoke runs; NOT full acceptance).")
    parser.add_argument("--require-full-schema-validator", action="store_true", help="Fail if jsonschema package is not installed.")
    args = parser.parse_args(argv)

    try:
        raw_out = args.out_dir if args.out_dir is not None else (Path.cwd() / "results")
        safe_out = prepare_safe_output_dir(raw_out, create_run_subdir_if_nonempty=args.create_run_subdir)
        info = run_reproduction(
            out_dir=safe_out,
            tests_dir=args.tests_dir.resolve() if args.tests_dir else None,
            clean=False,
            create_run_subdir=args.create_run_subdir,
            run_tests=not args.no_tests,
            require_full_schema_validator=args.require_full_schema_validator,
        )
        return int(info["overall_exit_code"])
    except TRRError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
