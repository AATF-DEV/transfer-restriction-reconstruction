# Quantity Semantics & Business Invariants

In `0.1.0`, all quantity, allocation, capacity, joint shared-wallet feasibility, and effective-determination checks are centralized in [`src/transfer_restriction_reconstruction/quantities.py`](../src/transfer_restriction_reconstruction/quantities.py). Every entrypoint — `validate_record_semantics`, `validate_record_set`, `append_exception_record`, `append_exception_record_with_result`, `--prior-record`, `--history-file`, and the Python API — enforces the exact same rules uniformly across all record statuses, including `AMENDED`. See [`quantity-feasibility.md`](quantity-feasibility.md) for the full joint feasible-interval intersection contract.

## 1. Quantity Definitions (`null` vs. `0`)

| Symbol | Field | Type | Meaning |
|---|---|---|---|
| `B` | `position_balance` | Non-null integer `>= 0` | Total position or shared-wallet balance |
| `C` | `closing_transfer_capacity` / numeric effective determination | Nullable integer `0 <= C <= B` | Resolved ordinary outbound transfer capacity at `C` |
| `A` | `affected_quantity` | Nullable integer `0 <= A <= B` | Confirmed restricted total at `C` (`null` means unknown, **not** zero) |
| `U` | `unallocated_portion` | Nullable integer `0 <= U <= A <= B` | Unattributed subset of confirmed restricted total `A` |
| `Q` | `quantity_under_review` | Non-null integer `0 <= Q <= B` | Quantity currently pending resolution or allocation |
| `[L, H]` | `capacity_bounds` | Nullable 2-int list `0 <= L <= H <= B` | Feasible ordinary transfer capacity bounds |

`null` represents *unknown / not established*, whereas `0` represents *established zero*. The two values are never interchangeable.

## 2. Core Invariants

1. **Non-negative strict integers**: Booleans, floats, strings, and negatives are rejected for every numeric quantity field (`B`, `A`, `U`, `Q`, `C`, `L`, `H`, `customer_bounds`, and `customer_balances` entries).
2. **Range bounds**: `B >= 0`, `0 <= A <= B`, `0 <= U <= B`, `0 <= Q <= B`, `0 <= C <= B`, `0 <= L <= H <= B`.
3. **Subset invariant (`U <= A`)**: Whenever both `affected_quantity` (`A`) and `unallocated_portion` (`U`) are non-null, `0 <= U <= A`. Even when `A` is `null`, `U` implies at least `U` units are restricted so `C <= B - U` and `L + U <= B`.
4. **Omnibus-context requirement for positive `U`**: A positive `unallocated_portion` (`U > 0`) is permitted only when the record carries an omnibus allocation context (`scope` in `{"omnibus_partial_hold", "omnibus_wallet_block"}` or non-null `customer_bounds`). Ordinary `amount_hold` records cannot bypass conservation by filling in a positive `unallocated_portion`.
5. **Unconditional conservation (`A + C == B`)**: Whenever the effective determination is a resolved integer capacity `C` and `affected_quantity` (`A`) is non-null:
   - `capacity_bounds` must be non-null with `L <= C <= H`,
   - `unallocated_portion` must be `0` or `null`,
   - `A + C == B` holds **unconditionally** (never skipped when `U > 0`).
6. **Non-additive omnibus customer bounds & joint feasibility**: When `customer_bounds` and wallet `capacity_bounds = [L, H]` are both present, each customer upper bound satisfies `chi <= H` (and `chi <= bi` when `customer_balances` is known), and the joint wallet capacity interval `[lo, hi]` must be non-empty (see [`quantity-feasibility.md`](quantity-feasibility.md)). Individual customer upper bounds are **not** additive as guaranteed transferable total, though `sum(clo) <= C <= sum(chi) + rem_bal` must admit at least one feasible capacity `C`.
7. **Status / determination alignment**:
   - `effective_determination(record)` returns `amended_determination` when non-null, otherwise `initial_determination`.
   - `UNKNOWN`: `escalation_required = true`, `capacity_bounds = null`.
   - `UNALLOCATED`: `escalation_required = true`, omnibus context required, `capacity_bounds` non-null, `U > 0`, `Q >= U`, and feasible wallet capacity intersection must be non-empty (when `A` is known, `L <= B - A <= H`; when `A` is `null`, `L + U <= B`).
   - `WALLET_BLOCKED_UNATTRIBUTED`: `escalation_required = true`, omnibus context required, `capacity_bounds = [0, 0]`, `A == B` (when known), `U > 0` (when `B > 0`), `Q >= U`, and every customer bound is `[0, 0]` (when present).
   - `WALLET_BLOCKED_ATTRIBUTED`: omnibus context required, `capacity_bounds = [0, 0]`, `U` is `0` or `null`, `A == B` (when known), and every customer bound is `[0, 0]` (when present).
8. **`AMENDED` is a processing status, not an exemption**: `validate_effective_determination` applies the exact same rules to `amended_determination` while preserving the historical meaning of `initial_determination` (which must remain immutable across an amendment chain).
9. **No spurious sum constraint `A + U + Q <= B`**: Because `U` is a subset of `A` and `Q` may overlap with `A` or `U` during unresolved reviews, the engine does **not** impose `A + U + Q <= B`.

## 3. Shared Validation Entrypoints

| Function | Role |
|---|---|
| `validate_quantity_invariants` | Checks strict types, non-negativity, balance ranges, and `customer_bounds` / `customer_balances` structure |
| `validate_allocation_invariants` | Enforces `U <= A`, omnibus context for `U > 0`, and non-additive customer-bound consistency |
| `validate_capacity_invariants` | Enforces `L <= C <= H`, `U in {0, null}`, and unconditional `A + C == B` |
| `validate_quantity_feasibility` | Enforces joint feasible-interval intersection across `[0, B]`, `[L, H]`, `B - A`, `B - U`, and complete/partial customer bounds |
| `validate_effective_determination` | Aligns record status, `effective_determination`, escalation flag, and state-specific rules |
| `validate_record_quantities_and_determination` | Orchestrates all five checks plus `AMENDED` linkage rules |
