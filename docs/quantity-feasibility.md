# Joint Shared-Wallet Quantity Feasibility

`0.1.0` enforces joint mathematical feasibility across wallet balance, wallet capacity bounds, confirmed restricted quantity, unallocated restricted quantity, effective determination, net active finalized restrictions derived from canonically ordered `event_references`, and customer-level capacity bounds via `derive_active_restrictions_from_event_refs(...)` and `validate_quantity_feasibility(...)` in [`src/transfer_restriction_reconstruction/quantities.py`](../src/transfer_restriction_reconstruction/quantities.py).

## 1. Variables

| Symbol | Record Field | Meaning |
|---|---|---|
| `B` | `position_balance` | Total position or shared-wallet balance (`int >= 0`) |
| `A` | `affected_quantity` | Confirmed restricted total (`int | null`; `null` = unknown, not `0`) |
| `U` | `unallocated_portion` | Unattributed subset of confirmed restricted units (`int | null`) |
| `Q` | `quantity_under_review` | Quantity under review (`int >= 0`) |
| `C` | numeric effective determination | Resolved wallet ordinary outbound transfer capacity |
| `[L, H]` | `capacity_bounds` | Permitted interval for wallet ordinary outbound transfer capacity |
| `[li, hi]` | `customer_bounds[i]` | Feasible ordinary transfer capacity bounds for customer `i` |
| `bi` | `customer_balances[i]` | Known balance for customer `i` (optional on record; cross-checked against position input when provided) |
| `hi_attr` | derived from `event_references` | Sum of net active finalized pre-close `hold_on` amounts attributed to customer `i` (after applying `release`, excluding `reverted` and post-close events) |
| `H_unattr` | derived from `event_references` | Sum of net active finalized pre-close `hold_on` amounts without attribution |

## 2. Feasible-Interval Containment & Attributed-Hold Contract

For every applicable non-null constraint, there must exist at least one integer wallet transfer capacity `C` and integer per-customer capacities `xi` in `[li, hi]` satisfying:

```text
c_lo = max(0, L [if bounds known], eff_det [if numeric], B - A [if A known])
c_hi = min(B, H [if bounds known], eff_det [if numeric], B - A [if A known], B - U [if U known], B - (sum(hi_attr) + H_unattr) [if finalized active holds known], B - (sum(hi_attr) + U) [if U known and finalized active holds known])
c_star = max(c_lo, sum(li) [if customer_bounds present])
```

Feasibility requires `c_lo <= c_hi`, `c_star <= c_hi`, and:

- **`L <= B - A <= H` when `A` is known**: Wallet bounds `[L, H]` must contain `B - A`. Bounds such as `[81, 82]` or `[0, 79]` for `B=100, A=20` are rejected; intervals containing `80` are accepted only if all other constraints also hold.
- **`L + U <= B` even when `A` is `null`**: `affected_quantity = null` is **not** blanket-banned, while a known unallocated restricted quantity `U` caps wallet capacity at `B - U`.
- **Joint attributed + unallocated constraint**: Attributed finalized holds (`sum(hi_attr)`) and declared unallocated holds (`U`) are disjoint. When `A` is `null` and `U` is known alongside active attributed holds, `sum(hi_attr) + U <= B`, `L <= B - (sum(hi_attr) + U)`, and `C <= B - (sum(hi_attr) + U)` are enforced without double-counting `H_unattr` (already inside `U`).
- **Canonical ordering & active attributed hold bounds**: On omnibus records with complete history coverage (and without `AMBIGUOUS_EVENT_ORDER`), finalized non-excluded pre-close `event_references` are replayed in canonical `(block_number, transaction_index, log_index)` order (using `canonical_event_sort_key` from `ordering.py`, never sorting by `event_id` when order keys exist). Legacy records omitting order keys use bounded feasibility replay (`order_verification_scope`) for order-sensitive same-tick ties. For every customer `i` with known balance `bi`, `hi <= bi - hi_attr` must hold. For Alice (`60`, attributed hold `20`) and Bob (`40`, hold `0`) with wallet capacity `80`, only `(40, 40)` is accepted; the 20 other integer assignments summing to `80` (such as `(60, 20)`) are rejected.
- **Unattributed hold & conservation bounds**: `H_unattr <= U`, `sum(hi_attr) + H_unattr <= A` (when `A` known), `sum(hi_attr) + U <= A` (when both known), and `sum(hi_attr) + U <= B`. Active wallet-wide blocks force `C == 0` and every `customer_bounds[i] == [0, 0]`.
- **Complete vs. partial customer coverage (`customer_bounds_coverage`)**:
  - Complete sets (`rem_bal = 0`): `rem_r = 0`, requiring `c_star <= sum(min(hi, bi - hi_attr, c_star))`.
  - Partial sets: `rem_bal = B - sum(bi_listed)` (if known) minus any attributed holds on omitted customers (`rem_r = rem_bal - h_omitted`), requiring `h_omitted <= rem_bal` and `c_star <= sum(min(hi, bi - hi_attr, c_star)) + min(rem_r, c_star)`.
  - Forged `customer_bounds_coverage` flags are rejected when cross-checked against `position.customer_balances`.
- **Non-additivity preserved**: Customer upper bounds are never required to equal wallet capacity (`sum(hi) == C` is **not** required), and no spurious `A + U + Q <= B` inequality is imposed.

## 3. Uniform Enforcement

The exact same `derive_active_restrictions_from_event_refs` and `validate_quantity_feasibility` checks run across `validate_record_semantics`, `validate_record_set`, `append_exception_record`, `append_exception_record_with_result`, `--prior-record`, `--history-file`, and the Python API for all statuses (`RESOLVED`, `UNKNOWN`, `UNALLOCATED`, `WALLET_BLOCKED_ATTRIBUTED`, `WALLET_BLOCKED_UNATTRIBUTED`, and `AMENDED`).
