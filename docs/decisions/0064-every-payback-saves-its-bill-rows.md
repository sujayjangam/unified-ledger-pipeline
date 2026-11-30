# ADR-0064: Every "Mark paid" saves its bill rows, and old paybacks get theirs by script

**Status:** Accepted
**Date:** 2026-12-01
**Issue:** [#188](https://github.com/sujayjangam/unified-ledger-pipeline/issues/188)
**Code:** `app/services/balances.py::line_parts`, `::payment_rows`;
`scripts/backfill_payback_rows.py`

## Problem

ADR-0052 gave bill rows only to a payback on a shortened line. A "Mark paid" on a normal line
was saved with none, so every read worked out again which bills it paid, from the bills of the
day. ADR-0063 keeps that to bills dated on or before the payback, but the answer was still never
fixed: which bills show as paid could change after the payback was made.

## Decision

```mermaid
flowchart LR
    C["Mark paid card opens"] --> L["line_parts: the line's bills,<br/>a normal line too (one hop)"]
    L --> P["Confirm: payment_rows<br/>trims to the amount"]
    P --> S["settlement_bills rows<br/>saved with the payback"]
    O["Old payback,<br/>no rows"] --> B["backfill script: shares it cleared<br/>on its own date (ADR-0063)"]
    B --> S
```

- A normal line is one hop: the member's open shares of the receiver's bills, oldest first.
  `payment_rows` takes members in `_pay_back`'s order (beneficiary first, then largest), so the
  rows clear what the rowless payback would, and anything over is owed back as before. Where
  simplifying moved part of a member's debt, the rows clear the line as shown, in full;
  rowless followed the raw debts and left a remainder on it.
- The backfill writes rows for old paybacks after they were saved, the one exception to rows
  being written with the payback. It writes only if every shown output is identical with and
  without the rows; only the paybacks screen may change, since it can now name the bills.
- A payback with nothing behind it on a bill (paying back an overpayment) still has no rows. It
  can reach only bills dated on or before it (ADR-0063).
- Stored rows are the record; whether a share is paid stays worked out from them, never a
  stored flag, so a bill delete or undo can't leave it wrong.

Evidence: on live data the dry run gave 15 rows for 6 paybacks on one trip; the bill tab, the
Summary tab, `/trip_bals` and "paid on behalf" were identical with them, read back from a Neon
branch. A full "Mark paid" on each of the 17 live normal lines gave the same screens with rows
as rowless on 16; on the 17th, rowless left 23.07 of a 540.35 line and moved three others,
while the rows cleared it and left every other line as it was.

## Rejected

- **A settled flag on each bill:** a bill has one share per person, and a stored copy of what
  the rows already say drifts on a delete or undo.
- **Leave old paybacks rowless:** ADR-0063 limits them, but their bills would still be decided
  again on every read.
