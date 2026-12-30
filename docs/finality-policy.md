# Finality Policy and Scope Separation

In `0.1.0`, three distinct evidentiary dimensions are evaluated independently and never conflated:

| Dimension | Question Answered | Schema / Input Representation |
|---|---|---|
| **Historical coverage** | Is the record of relevant restriction events complete through closing tick `C`? | `coverage[]` with `scope: "history"` (default) |
| **Ledger finality** | Have visible events reached confirmed settlement (or been reverted)? | `finality_assertions[]` or `coverage[]` with `scope: "finality"`, plus per-event finality timestamps |
| **Customer attribution** | Can active shared-wallet restrictions be allocated to individual customers? | `attributed_customer` + `attribution_observed_tick` on events |

Completeness in any one dimension never establishes completeness in another.

## Explicit Finality Policy (`finality_policy`)

Callers declare the policy explicitly via `finality_policy` in `position_input.schema.json`, `--finality-policy` on `explain.py`, or `EvidenceBundle.finality_policy`:

- **`"event_driven"`** (default for general external inputs): Finality assertions observed by `R` are honored if present (incomplete or conflicting visible assertions block resolution), while the absence of a finality assertion does not block an otherwise complete history unless an individual event has pending, missing, or conflicting finality state.
- **`"require_assertion"`** (explicitly set for finality/reorg suites such as `SEC-08A/B`): Requires a visible complete `scope: "finality"` assertion covering `through_tick >= C` at `observed_tick <= R`. Missing or incomplete visible finality assertions yield `UNKNOWN` with `PENDING_FINALITY`.

The policy is never deduced from whether future finality assertions happen to appear in the raw input bundle.

## Three-Stage Prefix-Invariant Projection

An event opts into the finality lifecycle **statically** if it supplies `finality_outcome`, `finality_at_close`, or `requires_explicit_finality_time: true`. Bare non-null `finalized_tick` or `reorg_reverted_tick` on a non-lifecycle legacy event are rejected in `adapters.py` (`InputContractError`) so legacy vs. lifecycle classification never depends on whether a future timestamp field is present.

1. **Static policy**: `finality_policy` and `requires_explicit_finality_time` are determined purely from explicit static metadata.
2. **Evidence visibility projection (`project_event_finality_at_as_of`)**: Projects `finalized_tick` and `reorg_reverted_tick` strictly to `<= R`, returning a frozen `VisibleFinalityEvidence` carrying **zero** future timestamps and **zero** future-existence boolean flags (`has_future_fin` / `has_future_reorg` do not exist).
3. **Finality determination (`determine_event_finality`)**: Consumes only `VisibleFinalityEvidence`:
   - Plain legacy events (`requires_explicit_finality_time == False`, `declared_outcome == "finalized"`, neither timestamp visible) remain finalized ordinary log entries.
   - Simultaneous visible `finalization_observed_at` and `reversion_observed_at`, or a visible timestamp contradicting `declared_outcome`, produce `"conflicting"` (`CONFLICTING_EVIDENCE` and a typed `EVENT_FINALITY_CONFLICT`).
   - When neither timestamp is visible at `R`:
     - `declared_outcome == "pending"` yields `"pending"` (`PENDING_FINALITY`) with neutral wording:
       `"Finality outcome has not been established from evidence available at the review tick."`
       If a complete finality assertion (`scope: "finality"`) is also visible at `R`, that contradiction emits `CONFLICTING_EVIDENCE` (`EVENT_FINALITY_CONFLICT`).
     - `declared_outcome` in `{"finalized", "reverted"}` **always** yields `"missing_confirmation_time"` (`MISSING_CONFIRMATION_TIME`) with neutral wording:
       `"Independent confirmation or reversion timestamp has not been established from evidence available at the review tick."`
       This output is **identical** whether a future confirmation/reversion timestamp is omitted, `null`, or `> R`, and does **not** emit `CONFLICTING_EVIDENCE` against `fin_cov_complete = True`.

For imported linked exception records (`--prior-record`, `--history-file`), `validate_provenance_timestamps_and_consistency` additionally enforces `finality_observed_tick <= record.observation_time.review_tick` and `finality_timestamp_observed <= record.observation_time.review_tick` — see [`historical-provenance-validation.md`](historical-provenance-validation.md).

### Prefix Invariance vs. Missing Finality Timestamps

An observer at `R` cannot distinguish an omitted future timestamp from a timestamp arriving at `R' > R`, so `MISSING_CONFIRMATION_TIME` and `PENDING_FINALITY` cannot be branched on invisible future fields without breaking prefix invariance (`Visible(H1, R) == Visible(H2, R) => Reconstruct(H1, C, R, P) == Reconstruct(H2, C, R, P)`). `0.1.0` resolves this strictly in favor of **prefix invariance**:

- No un-timestamped explicit `"finalized"`/`"reverted"` declaration is ever treated as finalized or reverted.
- No future confirmation or reversion outcome is ever leaked before its observation tick.
- No invisible future timestamp can ever change status, reason codes, conflicts, or explanations at `R`.
- Visible conflicts (`outcome == "pending"` vs `finalized_tick <= R`, `finalized_tick <= R` vs `reorg_reverted_tick <= R`, etc.) are always preserved.

