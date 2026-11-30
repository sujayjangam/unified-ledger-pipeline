"""Give every old payback without bill rows the rows it really paid (#188, ADR-0064).

A payback saved with no `settlement_bills` rows (an old one, or a "Mark paid" on a normal
line before #188) is worked out again on every read. Bills and paybacks replay in date order
since #186, so on its own date each one cleared a fixed set of bill shares. This script
writes those shares as rows, so the payback stays on those bills for good.

Run from the repo root. Point DATABASE_URL at a Neon branch first and check the host it prints:

    python -m scripts.backfill_payback_rows            # dry run: prints the rows and the check
    python -m scripts.backfill_payback_rows --write    # same, then inserts the rows

For every trip and the everyday scope it prints each rowless payback's proposed rows, then
checks that the rows change nothing that is shown: the trip sheet, the Summary tab,
/trip_bals and its payments, and "paid on behalf" must be identical with the rows and
without them. Only the paybacks screen may change, since it can now name the bills. If any
other output differs, nothing is written. A payback that cleared nothing gets no rows and
stays rowless. Rerunning is safe: a payback that already has rows is never touched, and the
insert itself skips any payback that gained rows in the meantime.

Like seed_directory.py, it is kept after it has run, as the record of how the rows came to be.
"""

import argparse
import sys

from sqlalchemy import text

from app.database import get_engine, get_read_connection
from app.services import balances
from app.services.ledger_queries import get_trip_settlements, get_trip_split_entries
from app.services.trip_sheet import sheet_rows, summary_rows
from app.services.trips import trip_families
from app.services.utils import get_sgt_now


def proposed_rows(entries, families, settlements) -> dict:
    """{settlement id: [row, ...]} for each rowless payback that cleared any share."""
    log = []
    balances._fold_debts(entries, families, settlements, share_log=log)
    rows = {}
    for settlement, took in zip(settlements, log):
        if took:  # None: it has rows already. {}: it cleared nothing, so it stays rowless.
            # The same order and shape as get_trip_settlements reads them back.
            rows[settlement['id']] = [
                dict(transaction_id=tid, for_id=person, cents=cents)
                for (tid, person), cents in sorted(took.items(), key=lambda kv: (kv[0][0], kv[0][1]))]
    return rows


def shown(entries, families, settlements, names, now) -> dict:
    """Everything a person sees that the rows must not change, keyed by screen."""
    out = {
        "trip sheet": sheet_rows("trip", entries, settlements, families, names, now)[2:],
        "summary tab": summary_rows("trip", entries, settlements, families, names, now)[1:],
        "/trip_bals payments": balances.trip_payments(entries, families, settlements),
    }
    for currency in sorted({e["currency"] for e in entries} | {s["currency"] for s in settlements}):
        out[f"/trip_bals {currency}"] = balances.trip_balance_lines(
            entries, names, families, settlements, currency)
        out[f"paid on behalf {currency}"] = balances.behalf_totals(
            entries, families, settlements, currency)
    return out


def paybacks_screens(entries, families, settlements, names) -> dict:
    """The paybacks screen per currency, which may change: it can now name the bills."""
    return {currency: balances.trip_payback_lines(entries, names, families, currency, settlements)
            for currency in sorted({s["currency"] for s in settlements})}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="insert the rows (default: dry run)")
    args = parser.parse_args()

    engine = get_engine()
    print(f"Database host: {engine.url.host}")
    print("Mode:", "WRITE" if args.write else "dry run (nothing is written)")
    now = get_sgt_now()
    with get_read_connection() as conn:
        trips = conn.execute(text("SELECT id, name FROM trips ORDER BY id")).all()
        names = dict(conn.execute(text("SELECT id, display_name FROM participants")).all())
        scopes = [(trip_id, name, dict(trip_families(conn, trip_id))) for trip_id, name in trips]
    scopes.append((None, "everyday (no trip)", {}))

    to_write, failed = {}, False
    for trip_id, scope_name, families in scopes:
        entries, settlements = get_trip_split_entries(trip_id), get_trip_settlements(trip_id)
        if entries is None or settlements is None:
            print(f"\n{scope_name}: could not read bills or paybacks. Nothing will be written.")
            failed = True
            continue
        rows = proposed_rows(entries, families, settlements)
        rowless = [s for s in settlements if not s["bills"]]
        print(f"\n=== {scope_name}: {len(settlements)} paybacks, {len(rowless)} without bill rows")
        if not rowless:
            continue
        bill_name = {e["transaction_id"]: f"{e['date']} {' '.join(e['description'].split())[:40]}"
                     for e in entries}
        for s in rowless:
            who = f"{names.get(s['from_id'])} -> {names.get(s['to_id'])}"
            if s["for_id"] is not None:
                who += f" for {names.get(s['for_id'])}"
            print(f"  payback #{s['id']} {s['date']} {who}: {s['cents']} cents {s['currency']}")
            if s["id"] not in rows:
                print("    cleared nothing on its date: stays without rows")
            for row in rows.get(s["id"], ()):
                print(f"    {row['cents']:>8} cents  {names.get(row['for_id'])}'s share of "
                      f"{bill_name.get(row['transaction_id'], row['transaction_id'])}")
        with_rows = [dict(s, bills=rows[s["id"]]) if s["id"] in rows else s for s in settlements]
        before = shown(entries, families, settlements, names, now)
        after = shown(entries, families, with_rows, names, now)
        changed = [key for key in before if before[key] != after[key]]
        if changed:
            failed = True
            print(f"  CHECK FAILED, these would change: {', '.join(changed)}")
        else:
            print(f"  check: all {len(before)} outputs identical with the rows")
        old_screens = paybacks_screens(entries, families, settlements, names)
        new_screens = paybacks_screens(entries, families, with_rows, names)
        for currency in old_screens:
            if old_screens[currency] != new_screens[currency]:
                print(f"  paybacks screen {currency} changes (it can name the bills now):")
                for line in sorted(set(old_screens[currency]) - set(new_screens[currency])):
                    print(f"    - {line}")
                for line in sorted(set(new_screens[currency]) - set(old_screens[currency])):
                    print(f"    + {line}")
        to_write.update(rows)

    total = sum(len(r) for r in to_write.values())
    print(f"\n{total} rows for {len(to_write)} paybacks.")
    if failed:
        print("Not writing: a check failed or a scope couldn't be read.")
        return 1
    if not args.write or not to_write:
        print("Dry run: nothing written." if not args.write else "Nothing to write.")
        return 0
    with engine.begin() as conn:  # One transaction: every row or none.
        for settlement_id, rows in to_write.items():
            # Lock the payback, then skip it if it gained rows since it was read (a rerun).
            conn.execute(text("SELECT 1 FROM settlements WHERE id = :id FOR UPDATE"),
                         {"id": settlement_id})
            if conn.execute(text("SELECT 1 FROM settlement_bills WHERE settlement_id = :id LIMIT 1"),
                            {"id": settlement_id}).first():
                print(f"  payback #{settlement_id}: has rows already, skipped")
                continue
            conn.execute(text("""
                INSERT INTO settlement_bills (settlement_id, transaction_id, for_participant_id, cents)
                VALUES (:settlement_id, :transaction_id, :for_id, :cents)
            """), [dict(settlement_id=settlement_id, **row) for row in rows])
            print(f"  payback #{settlement_id}: {len(rows)} rows")
    print("Written. Rerun as a dry run: only paybacks that cleared nothing stay without rows.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
