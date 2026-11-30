# ADR-0063: A payback clears only bills dated on or before it

**Status:** Accepted
**Date:** 2026-12-01
**Issue:** [#186](https://github.com/sujayjangam/unified-ledger-pipeline/issues/186)
**Code:** `app/services/balances.py::_fold_debts`, `::_replay_order`

## Problem

Balances added every bill first, then replayed every payback. A payback with no bill rows (old,
or a "Mark paid" on a plain line) was spread over the family's debts as they stand *today*, so a
bill logged after it could take some of its money. The trip sheet then ticked shares nobody had
paid back and reopened a bill that had been paid.

## Decision

```mermaid
flowchart LR
    B["Bills and paybacks"] --> O["Sort by date<br/>(bills first on a tie)"]
    O --> R{"Payback has<br/>bill rows?"}
    R -- no --> D["Replays at its own date:<br/>sees only earlier bills"]
    R -- yes --> L["Replays no earlier than<br/>the latest bill it names"]
```

- Every balance screen reads this one replay, so `/trip_bals`, the paybacks screen and the trip
  sheet stay in step.
- A payback with no date replays after every bill, and a bill with no date before every payback:
  the old order.
- More than was owed on the payback's date is owed back to the giver; a later bill never takes it.
  Debt lines still net person to person, as before.

Evidence: on live data only one trip changed: two sheet rows went back to the bills really paid,
and the paybacks screen named each person's share of those bills. `/trip_bals` payments were
identical on every trip.

Follow-up: a payback without bill rows is still worked out again on every read. Every
"Mark paid" saving its bill rows, and a script giving the old ones rows, come next under their
own issue; this rule stays as the replay those rows are worked out from.

## Rejected

- **Date order for paybacks with bill rows too:** a card dated before the bill it names (a booking
  logged at its stay date) would no longer find that bill.
