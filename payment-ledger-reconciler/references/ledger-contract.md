# Ledger processing contract

## Required fields

The header row must contain `RECORD_TYPE`, `DESCRIPTION`, `EXTERNAL_REFERENCE`, `NET_CREDIT_AMOUNT`, `NET_DEBIT_AMOUNT`, `GROSS_AMOUNT`, `MP_FEE_AMOUNT`, `SHIPPING_FEE_AMOUNT`, and `BALANCE`. `CURRENCY` is optional, but a run stops if populated detail rows contain multiple currencies. The last populated row must have `RECORD_TYPE = Total`.

## Deletion selection

A removable row must satisfy all conditions:

- `DESCRIPTION` is exactly `Payment` after trimming.
- `10 < NET_CREDIT_AMOUNT < 35`.
- `EXTERNAL_REFERENCE` does not start with `WDLI`.
- It is a detail row, not the initial balance or Total row.

Amounts are converted to integer cents. The seeded subset search supports an exact value such as `225.00` or an inclusive range such as `200-250`. If no subset exists, the script exits without exporting and reports nearby reachable totals when available.

## Balance and WDLI order

After compacting the selected rows:

1. Preserve the initial balance.
2. Recalculate non-WDLI detail rows as `current BALANCE = previous BALANCE + NET_CREDIT_AMOUNT - NET_DEBIT_AMOUNT`.
3. During this first pass, leave WDLI rows unchanged and use their existing balance as the boundary for subsequent ordinary rows.
4. Require each WDLI reference to form exactly three contiguous rows with debit, credit, debit directions.
5. Set every nonzero WDLI credit or debit to the recalculated balance immediately before the group. Set `GROSS_AMOUNT = credit - debit` and rebuild the three group balances. The group must end at zero.
6. Verify the recurrence across every detail row. A malformed group or nonzero WDLI ending balance is an error, not a best-effort case.

## Total row

Exclude the Total row itself:

- `G Total = SUM(G detail) - SUM(H detail)`
- `H Total = 0`
- `I Total = SUM(I detail)`
- `J Total = SUM(J detail)`
- `K Total = SUM(K detail)`
- `P Total = 0`

## Command options

Use the bundled Node executable after placing the script beside a `node_modules` symlink:

```text
node reconcile-ledger.mjs --inspect-only --input SOURCE.xlsx --delete-amount 225.00 [--seed 20260913] [--sheet Sheet0]
node reconcile-ledger.mjs --input SOURCE.xlsx --delete-amount 225.00 --output NEW.xlsx [--seed 20260913] [--sheet Sheet0]
```

Use the same seed for inspection and writing. If no seed is supplied, copy the generated seed from the inspection result into the write command.

The write command returns JSON containing the output path, temporary preview paths, deleted rows, actual deletion amount, WDLI withdrawals, ending balance, and Total values.
