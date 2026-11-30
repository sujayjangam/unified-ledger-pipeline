"""The backfill's rows pin old paybacks to what they paid on their own date (#188), offline."""

from app.services.balances import open_bill_shares, trip_payments, unit_balances
from scripts.backfill_payback_rows import proposed_rows

LEES = {3: 'Lee', 4: 'Lee'}


def bill(transaction_id, day, splits, payer=1):
    return dict(transaction_id=transaction_id, paid_by=payer, splits=splits, currency='SGD', date=day)


def payback(settlement_id, cents, day='2026-11-20', bills=(), **changes):
    return dict(id=settlement_id, from_id=3, to_id=1, for_id=None, cents=cents,
                currency='SGD', date=day, bills=list(bills), **changes)


ENTRIES = [bill('lodging', '2026-10-19', {3: 100, 4: 100}),
           bill('tickets', '2026-11-28', {3: 10, 4: 10})]


def test_rows_are_the_shares_cleared_on_the_paybacks_date_and_change_nothing_shown():
    """Carol pays 150 for the Lees on 20 Nov: her own 100 first, then 50 of Dave's lodging.
    The 28 Nov tickets are never in the rows, and the rows change no balance."""
    paid = [payback(7, 150)]
    rows = proposed_rows(ENTRIES, LEES, paid)
    assert rows == {7: [dict(transaction_id='lodging', for_id=3, cents=100),
                        dict(transaction_id='lodging', for_id=4, cents=50)]}
    with_rows = [dict(paid[0], bills=rows[7])]
    for check in (unit_balances, trip_payments, open_bill_shares):
        assert check(ENTRIES, LEES, with_rows) == check(ENTRIES, LEES, paid)


def test_paybacks_with_rows_or_that_cleared_nothing_get_none():
    """A payback with rows is left alone; one with nothing to clear on its date stays rowless."""
    named = payback(1, 100, bills=[dict(transaction_id='lodging', for_id=3, cents=100)])
    early = payback(2, 50, day='2026-10-01')  # before any bill: owed back to the giver
    assert proposed_rows(ENTRIES, LEES, [named, early]) == {}
