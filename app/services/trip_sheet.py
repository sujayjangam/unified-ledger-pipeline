"""Write-only trip workbooks, using the same gross bill shares as the settle card."""

import asyncio
import os
import shutil
import subprocess
import time
from decimal import ROUND_HALF_UP, Decimal

import httpx
from sqlalchemy import text

from app.add_expense import format_cents, format_money
from app.database import get_read_connection
from app.services.balances import (
    balance_currencies, behalf_totals, debts_before_simplifying, open_bill_shares,
    supplied_totals, trip_payments, unit_name, unit_of,
)
from app.services.ledger_queries import (
    get_trip_settlements, get_trip_split_entries, get_trip_unsplit_entries,
)
from app.services.one_currency import one_currency
from app.services.trip_rates import get_trip_rates
from app.services.trips import trip_families, trip_sheet_target
from app.services.utils import get_sgt_now

_trip_locks: dict[int, asyncio.Lock] = {}
_token: str | None = None
_token_until = 0.0
_off_printed = False
_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
_METADATA = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"


def _number(cents: int) -> float:
    """Convert canonical decimal money to a Sheets numeric cell."""
    # The shortest float repr round-trips to the same two-decimal text; all money
    # calculations happened in integer cents before this JSON boundary.
    return float(format_cents(cents))


def _amount(cents: int, currency: str) -> str:
    """Reuse the project's grouped money text without repeating the currency."""
    return format_money(cents, currency).removeprefix(currency + " ")


def offset_open_shares(entries, opened) -> tuple[dict, dict]:
    """Return display-only open shares and cents cleared by each opposite pair.

    Never mutate the payback allocation: these offsets are not stored settlements.
    """
    reduced, offsets, directions = dict(opened), {}, {}
    for entry in entries:
        payer = entry['paid_by']
        if payer is None:
            continue
        for person in entry['splits']:
            key = (entry['transaction_id'], person)
            if person != payer and opened.get(key, 0) > 0:
                directions.setdefault((person, payer, entry['currency']), []).append(key)
    for (person, payer, currency), keys in directions.items():
        if person >= payer:
            continue  # Each unordered pair is cleared once, in both directions.
        reverse = directions.get((payer, person, currency), [])
        amount = min(sum(opened[k] for k in keys), sum(opened[k] for k in reverse))
        for shares in (keys, reverse):
            remaining = amount
            # Entries retain query order: oldest date first, ties in received order.
            for key in shares:
                cleared = min(reduced[key], remaining)
                if cleared:
                    reduced[key] -= cleared
                    offsets[key] = cleared
                    remaining -= cleared
                if not remaining:
                    break
    return reduced, offsets


def sheet_rows(trip_name, entries, settlements, families, names, now, unsplit=()) -> list[list]:
    """Lay out every trip entry by date, with display-only opposite-share offsets.

    `unsplit` (entries with no split rows) is shown so nobody wonders whether an entry
    was logged, as ➖ Not split; it never reaches the balance maths.

    Pure: the same bills and paybacks always give the same rows, so the tests check the
    layout with no network. open_bill_shares replays every payback the way /trip_bals does
    and returns what is still open on each person's share of each bill; a share missing
    from it is fully paid. Gross shares stay visible, but opposite open shares between
    two people in one currency count as cleared on this tab only.
    """
    entries = tuple(entries)
    opened = open_bill_shares(entries, families, settlements)
    opened, offsets = offset_open_shares(entries, opened)

    def name_of(person):
        # Every participant is read, so this is a safety net: one odd id must never stop
        # the whole sheet from being written.
        return names.get(person, f"Person {person}")
    rows = [
        [f"{trip_name}: every trip entry, one row each, before netting"],
        [f"Updated {now.day} {now:%b %Y %H:%M} SGT. /trip_bals nets these into fewer payments, so its lines differ."],
        [],
        ["Date", "Bill", "Cur", "Bill total", "Owed to / paid by", "Owed by", "Share", "Paid back", "Still owed", "Status"],
    ]
    # Stable sort: split bills keep their query order within a day, unsplit ones follow.
    shown = sorted(entries + tuple(unsplit), key=lambda e: str(e["date"]))
    for entry in shown:
        payer, currency = entry["paid_by"], entry["currency"]
        if not entry["splits"]:
            rows.append([str(entry["date"]), " ".join((entry.get("description") or "").split()),
                         currency, _number(entry["amount"]),
                         name_of(payer) if payer is not None else "⚠️ no payer recorded",
                         "–", "", "", "", "➖ Not split"])
            continue
        owing, lines, total, left_total = [], [], 0, 0
        for person, cents in entry["splits"].items():
            if person == payer:
                continue  # A payer's own share is spending, never a debt to themselves.
            name = name_of(person)
            line = f"{name} {_amount(cents, currency)}"
            # With no payer the entry counts in no balance (unit_balances leaves it out), so
            # its shares are listed but never added up as owed.
            if payer is not None:
                left = opened.get((entry["transaction_id"], person), 0)
                total += cents
                left_total += left
                if not left:
                    line += " ✅"
                    if (entry['transaction_id'], person) in offsets:
                        line += " (offset)"
                else:
                    owing.append(name)
                    if left < cents:
                        line += f" ({_amount(left, currency)} left)"
            lines.append(line)
        rows.append([
            # The date is stored as text (YYYY-MM-DD), which also sorts correctly in the sheet.
            # The description is the raw message (ADR-0008), kept whole, on one line.
            str(entry["date"]), " ".join((entry.get("description") or "").split()), currency,
            _number(entry["amount"]),
            name_of(payer) if payer is not None else "⚠️ no payer recorded", "\n".join(lines),
            _number(total) if payer is not None else "",
            _number(total - left_total) if payer is not None else "",
            _number(left_total) if payer is not None else "",
            ("✅ Paid" if not left_total else "⏳ " + ", ".join(owing))
            if payer is not None else "⚠️ Not counted in balances",
        ])
    if not shown:
        rows.append(["No entries on this trip yet."])
    # Every row is exactly 10 cells (A..J), so a shorter row this time overwrites the
    # longer one from the last write instead of leaving its old cells behind.
    return [row + [""] * (10 - len(row)) for row in rows]


PAYBACKS_TAB = "Paybacks"
_PAYBACKS_WIDTH = 11  # A..K


def payback_rows(trip_name, entries, settlements, families, names, now, unsplit=()) -> list[list]:
    """The 'Paybacks' tab: who to pay back outside the bot, then every payback as recorded,
    one row per bill it cleared.

    The first table is for people who don't read the detail: when someone paid another
    family's trip debts, the bot counts those debts as cleared and never asks for the money
    again, so the family has to pay that person back directly. Its amounts are behalf_totals
    plus supplied_totals, the same figures as the Summary tab and /trip_bals. Help inside a family is left out.

    One line per row and no multi-line cells, so a sheet filter works on any column. The #
    column groups a payback's rows. Payback amount is the part of the payback on that row,
    so it adds up down the column with nothing counted twice: cents a payback has beyond its
    bill rows get their own row. Whole payback is text on the first row only, so it is never
    summed twice either.

    Display only: nothing here is netted or worked out, so it reads exactly what was saved.
    Pure, like sheet_rows, so the tests check it with no network.
    """
    # A bill row names its bill by id; look the words up from the bills already read. A
    # deleted bill is in neither list, so it gets a plain label, never a KeyError.
    bills = {e["transaction_id"]: e for e in tuple(entries) + tuple(unsplit)}

    def name_of(person):
        return names.get(person, f"Person {person}")

    entries, settlements = tuple(entries), tuple(settlements)
    rows = [
        [f"{trip_name} · paybacks"],
        [f"Updated {now.day} {now:%b %Y %H:%M} SGT."],
        [],
        ["Who to pay back outside the bot"],
        ["Someone paid these families' trip debts for them. The bot counts those debts as "
         "cleared, so it won't ask for this money anywhere else: pay the person back directly."],
    ]
    owed_back = []
    for currency in balance_currencies((), settlements, ()):
        sources = {}
        behalf, _ = behalf_totals(entries, families, settlements, currency, sources)
        supplied, _, supplied_in = supplied_totals(families, settlements, currency)
        for key, cents in supplied.items():
            behalf[key] = behalf.get(key, 0) + cents
            sources[key] = sorted({*sources.get(key, ()), *supplied_in[key]})
        for (giver, unit), cents in behalf.items():
            family = name_of(unit[1]) if unit[0] == "person" else unit_name(unit, names)
            owed_back.append((family, name_of(giver), cents, currency,
                              ", ".join(str(n) for n in sources.get((giver, unit), ()))))
    if owed_back:
        rows.append(["Family", "Pay back to", "Amount", "Cur", "Paid for you in payback #"])
        rows.extend([family, giver, _number(cents), currency, numbers]
                    for family, giver, cents, currency, numbers
                    in sorted(owed_back, key=lambda r: (r[3], -r[2], r[0], r[1])))
    else:
        rows.append(["Nobody paid for another family."])
    rows += [
        [],
        ["Every payback, one row per bill it cleared"],
        ["Rows with the same # are one payback. Payback amount is the part on that row, in the "
         "bills' currency; Whole payback is what changed hands, with the rate when it was "
         "another currency."],
        ["#", "Date", "From", "To", "Payback amount", "Cur", "Bill", "Bill date", "Share of",
         "Whole payback", "Note"],
    ]
    for number, s in enumerate(settlements, start=1):
        currency = s["currency"]
        paid_currency = s.get("paid_currency") or currency
        # The whole payback, as handed over, on every payback's first row.
        paid = f"{paid_currency} {_amount(s.get('paid_cents', s['cents']), paid_currency)}"
        if paid_currency != currency:
            if s.get("fx_rate") is not None:
                # fx_rate is a Decimal, which JSON can't carry: plain text, never 1E+1.
                paid += f" @ {Decimal(s['fx_rate']).normalize():f}"
        note = " ".join((s.get("note") or "").split())
        # (bill, bill date, share of, cents) for each row of this payback.
        parts = []
        for row in s.get("bills", ()):
            bill = bills.get(row["transaction_id"])
            label = ("(deleted bill)" if bill is None
                     else " ".join((bill.get("description") or "").split()))
            cents = row["cents"]
            # A row on a bill the receiver didn't pay is an offset (ADR-0052): the same money
            # passed on through a middle person, which the payback's direct rows already
            # count. Its amount goes in the words, never the column, or a payback on a
            # shortened line would add up to twice what was handed over.
            if row.get("payer_id") is not None and row["payer_id"] != s["to_id"]:
                label += f" (offset via {name_of(row['payer_id'])} {_amount(cents, currency)})"
                cents = None
            parts.append((label, "" if bill is None else str(bill["date"]),
                          name_of(row["for_id"]), cents))
        if not parts:
            parts.append(("– no bill rows saved (clears the line's oldest open bills)", "", "",
                          s["cents"]))
        elif (extra := s["cents"] - sum(p[3] or 0 for p in parts)) > 0:
            parts.append(("– not tied to a bill (overpaid, owed back)", "", "", extra))
        for i, (label, bill_date, share_of, cents) in enumerate(parts):
            rows.append([number, str(s["date"]), name_of(s["from_id"]), name_of(s["to_id"]),
                         "" if cents is None else _number(cents), currency, label, bill_date, share_of,
                         paid if i == 0 else "", note])
    if not settlements:
        rows.append(["No paybacks on this trip yet."])
    return [row + [""] * (_PAYBACKS_WIDTH - len(row)) for row in rows]


def summary_rows(trip_name, entries, settlements, families, names, now) -> list[list]:
    """Lay out netted totals and informational help from the same snapshot."""
    entries, settlements = tuple(entries), tuple(settlements)
    payments = trip_payments(entries, families, settlements)
    currencies = balance_currencies(entries, settlements, payments)

    def name_of(person):
        return names.get(person, f"Person {person}")

    def for_name(unit):
        return name_of(unit[1]) if unit[0] == 'person' else unit_name(unit, names)

    rows = [
        [f"{trip_name} · summary"],
        [f"Updated {now.day} {now:%b %Y %H:%M} SGT. Totals match /trip_bals; the first tab lists bills before netting."],
        [],
    ]
    for currency in currencies:
        done = [s['cents'] for s in settlements if s['currency'] == currency]
        remaining = [p.cents for cur, p in payments if cur == currency]
        rows.extend([[currency], ['Paybacks done', len(done), _number(sum(done))],
                     ['Still to settle', len(remaining), _number(sum(remaining))], []])
        other, own = behalf_totals(entries, families, settlements, currency)
        supplied, supplied_own, _ = supplied_totals(families, settlements, currency)
        for totals, extra in ((other, supplied), (own, supplied_own)):
            for key, cents in extra.items():
                totals[key] = totals.get(key, 0) + cents
        sections = [
            ('Paid on behalf of another family', [(name_of(g), for_name(u), c) for (g, u), c in other.items()]),
            ('Paid within own family', [(name_of(g), name_of(p), c) for (g, p), c in own.items()]),
        ]
        for title, items in sections:
            rows.append([title])
            if items:
                rows.append(['Paid by', 'Paid for', 'Amount'])
                rows.extend([giver, beneficiary, _number(cents)] for giver, beneficiary, cents
                            in sorted(items, key=lambda item: (-item[2], item[0], item[1])))
            else:
                rows.append(['None yet.'])
            rows.append([])
    if not currencies:
        rows.append(['No split bills on this trip yet.'])
    # Pad blank rows too so shorter sections cannot leave old values beside them.
    return [row + [''] * (5 - len(row)) for row in rows]


SETTLE_TAB = "Settle in SGD"
_SETTLE_WIDTH = 8


def _to_sgd(cents: int, currency: str, rates: dict) -> int:
    """Whole SGD cents at the trip's stored rate (bills' currency per SGD 1), half up."""
    if currency == 'SGD':
        return cents
    # Same rounding as one_currency, so a single payment converts to the same cents here.
    return int((Decimal(cents) / Decimal(rates[currency])).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _made_of(parts) -> str:
    """'AUD 130.30 + SGD 101.95 − MYR 253.30': each currency's part of one SGD line.

    A forward part with a `giver` is a 💡 shortcut's middle person passing money straight
    on: it clears a debt but isn't money this payer hands over, so counting it would add the
    same money twice. A reverse part (netting, saved from the receiver) still takes money off.
    """
    totals = {}
    for part in parts:
        if part.giver is not None and not part.reverse:
            continue
        sign = -1 if part.reverse else 1
        totals[part.currency] = totals.get(part.currency, 0) + sign * part.cents_in_currency
    text = ''
    for currency, cents in totals.items():
        if not cents:
            continue
        money = format_money(abs(cents), currency)
        text += (money if not text and cents > 0 else
                 f" {'+' if cents > 0 else '−'} {money}" if text else f"− {money}")
    return text


def settle_rows(trip_name, entries, settlements, families, names, rates, now) -> list[list]:
    """The 'Settle in SGD' tab's cells; settle_sheet also says how each row is styled."""
    return settle_sheet(trip_name, entries, settlements, families, names, rates, now)[0]


def settle_sheet(trip_name, entries, settlements, families, names, rates, now) -> tuple[list, dict]:
    """The 'Settle in SGD' tab: where each family stands, debts before and after simplifying,
    cost per person. Returns (rows, styles), styles being {row index: 'title' | 'header' |
    'total' | 'note'} for _settle_format; an unstyled row is plain data.

    Read-only, like the other tabs. Every SGD figure uses the trip's stored rates, the
    same ones as the 💱 All in SGD screen, and the payments are that screen's lines
    (one_currency), so the sheet and /trip_bals always agree. A missing rate is never
    looked up here (that happens only on the tap that opens the screen): the tab says so.
    """
    entries, settlements = tuple(entries), tuple(settlements)
    rates = rates or {}
    rows, styles = [], {}

    def add_row(row, style=None):
        # Every row goes through here, so its style index can never drift from its position.
        if style:
            styles[len(rows)] = style
        rows.append(list(row))

    def done(width=_SETTLE_WIDTH):
        return [row + [''] * (width - len(row)) for row in rows], styles

    def name_of(person):
        return names.get(person, f"Person {person}")

    def unit_label(unit):
        return name_of(unit[1]) if unit[0] == 'person' else unit_name(unit, names)

    # Bills with no payer are left out of /trip_bals (a ⚠️ line there), so here too.
    bills = [e for e in entries if e.get('paid_by') is not None]
    currencies = sorted({e['currency'] for e in bills} | {s['currency'] for s in settlements},
                        key=lambda c: (c != 'SGD', c))
    add_row([f"{trip_name} · settle in SGD"], 'title')
    add_row([f"Updated {now.day} {now:%b %Y %H:%M} SGT. Same lines as 💱 All in SGD in /trip_bals."],
            'note')
    # Paybacks with no bills left (every split bill deleted) can still be owed back to their
    # givers, so only a trip with neither has nothing to show.
    payments = trip_payments(entries, families, settlements)
    open_currencies = {currency for currency, _ in payments}
    missing = [c for c in currencies if c != 'SGD' and c not in rates]
    # The 💱 screen asks for rates only for currencies with payments still open. A currency
    # settled in full adds nothing to anyone's position, so without a rate it is left out
    # of the SGD totals (with a note) rather than stopping the tab.
    blocking = [c for c in missing if c in open_currencies]
    skipped = [c for c in missing if c not in open_currencies]
    if not bills and not settlements:
        add_row(['No split bills on this trip yet.'])
    else:
        for c in blocking:
            add_row([f"{c} rate not set yet: open 💱 All in SGD on /trip_bals, or tap ✏️ there."])
    if (not bills and not settlements) or blocking:
        return done()
    foreign = [c for c in currencies if c != 'SGD' and c not in skipped]
    add_row(['Rates: ' + ', '.join(f"{c} {Decimal(rates[c]).normalize():f}" for c in foreign)
             + ' per SGD 1.' if foreign else 'All bills are in SGD.'], 'note')
    if skipped:
        add_row([f"{', '.join(skipped)} fully settled, with no rate stored: left out of the SGD "
                 "totals below (it changes nobody's position)."], 'note')
    add_row([])

    def to_sgd(amount, currency):
        return 0 if currency in skipped else _to_sgd(amount, currency, rates)

    # Table 1. Every column is worked out per currency in cents and converted once, and the
    # position is the sum of the converted columns, so each row adds up to the cent:
    # fronted − share + paybacks given − paybacks received − paid for others = position.
    # Paybacks are taken on their clears side (the bills' currency), never the paid side,
    # whose own rate can differ from the trip's.
    def unit(person):
        return unit_of(person, families)

    columns = ('fronted', 'share', 'given', 'received', 'behalf')
    cents = {}  # (unit, column, currency) -> cents

    def add(u, column, currency, amount):
        cents[(u, column, currency)] = cents.get((u, column, currency), 0) + amount

    for e in bills:
        add(unit(e['paid_by']), 'fronted', e['currency'], e['amount'])
        for person, share in e['splits'].items():
            add(unit(person), 'share', e['currency'], share)
    for s in settlements:
        giver, receiver = unit(s['from_id']), unit(s['to_id'])
        if giver != receiver:  # A payback inside a family moves nothing between families.
            add(giver, 'given', s['currency'], s['cents'])
            add(receiver, 'received', s['currency'], s['cents'])
    for currency in currencies:
        other, _ = behalf_totals(entries, families, settlements, currency)
        for (giver, for_unit), amount in other.items():
            add(unit(giver), 'behalf', currency, amount)
            beneficiary = unit(for_unit[1]) if for_unit[0] == 'person' else for_unit
            add(beneficiary, 'behalf', currency, -amount)
    units = sorted({u for u, _, _ in cents}, key=lambda u: (u[0], str(u[1])))
    sgd = {(u, col): sum(to_sgd(v, cur) for (u2, c2, cur), v in cents.items()
                         if u2 == u and c2 == col)
           for u in units for col in columns}
    position = {u: sgd[(u, 'fronted')] - sgd[(u, 'share')] + sgd[(u, 'given')]
                - sgd[(u, 'received')] - sgd[(u, 'behalf')] for u in units}
    add_row(['Where each family stands (SGD)'], 'title')
    add_row(['Family', 'Fronted', 'Share', 'Paybacks given', 'Paybacks received',
             'Paid for others', 'Position'], 'header')
    for u in sorted(units, key=lambda u: (-position[u], unit_label(u))):
        add_row([unit_label(u)] + [_number(sgd[(u, col)]) for col in columns]
                + [_number(position[u])])
    add_row(['Total'] + [_number(sum(sgd[(u, col)] for u in units)) for col in columns]
            + [_number(sum(position.values()))], 'total')
    add_row(['Position: + is owed, − owes. Paid for others: + paid for another family, '
             '− another family paid for you (settled between families, never a debt here).'], 'note')

    # The check behind the table: per currency, in cents, before any conversion, the same
    # sum must equal what /trip_bals says each family is owed. A mismatch is shown, never hidden.
    engine = {}
    for currency, p in payments:
        payer = p.from_unit if p.from_unit[0] == 'family' else unit(p.from_unit[1])
        receiver = unit(p.to_unit[1])
        if payer != receiver:
            engine[(payer, currency)] = engine.get((payer, currency), 0) - p.cents
            engine[(receiver, currency)] = engine.get((receiver, currency), 0) + p.cents
    for u in units:
        for currency in currencies:
            got = sum(cents.get((u, col, currency), 0) * sign for col, sign in
                      zip(columns, (1, -1, 1, -1, -1)))
            if got != engine.get((u, currency), 0):
                add_row([f"⚠️ {unit_label(u)}'s {currency} figures don't match /trip_bals. "
                         "Trust /trip_bals."], 'note')
    add_row([])

    # Table 2: every person-to-person debt as the bills and paybacks leave it, before loops
    # cancel, shortcuts move a debt or families roll up, so the payments below can be traced
    # back to who really owes whom. Each currency stays its own line.
    raw = [(debtor, creditor, currency, owed, to_sgd(owed, currency))
           for currency, debts in debts_before_simplifying(entries, families, settlements).items()
           for (debtor, creditor), owed in debts.items()]
    add_row(['Debts before simplifying'], 'title')
    if raw:
        add_row(['From', 'Family', 'To', 'Currency', 'Amount', 'SGD'], 'header')
        for debtor, creditor, currency, owed, owed_sgd in sorted(
                raw, key=lambda d: (-d[4], name_of(d[0]), name_of(d[1]), d[2])):
            add_row([name_of(debtor), unit_label(unit(debtor)), name_of(creditor), currency,
                     _number(owed), _number(owed_sgd)])
        add_row(['Total', '', '', '', '', _number(sum(d[4] for d in raw))], 'total')
        add_row(["Who owes whom from the bills and paybacks, nothing netted or moved. Don't pay "
                 "from this: the payments below settle the same money in fewer steps."], 'note')
    else:
        add_row(['Nobody owes anybody.'])
    add_row([])

    # Table 3: the 💱 All in SGD lines. A paid line drops out, so there is nothing to tick.
    lines = one_currency(payments, families, {c: Decimal(r) for c, r in rates.items()})
    between = [ln for ln in lines if (ln.from_unit if ln.from_unit[0] == 'family'
                                      else unit(ln.from_unit[1])) != unit(ln.to_person)]
    inside = [ln for ln in lines if ln not in between]
    add_row(['Payments to make, after simplifying (SGD)'], 'title')
    if between:
        add_row(['From', 'To', 'SGD', 'Made of'], 'header')
        for ln in between:
            add_row([unit_label(ln.from_unit), name_of(ln.to_person), _number(ln.sgd_cents),
                     _made_of(ln.parts)])
    else:
        add_row(['Nothing left to settle between families.'])
    add_row(['Paybacks done', len(settlements),
             _number(sum(to_sgd(s['cents'], s['currency']) for s in settlements))], 'total')
    if inside:
        add_row([])
        add_row(['Inside families'], 'title')
        add_row(['From', 'To', 'SGD', 'Made of'], 'header')
        for ln in inside:
            add_row([unit_label(ln.from_unit), name_of(ln.to_person), _number(ln.sgd_cents),
                     _made_of(ln.parts)])
    add_row([])

    # Table 4: each person's share of the split bills, each currency in its own money.
    share = {}
    for e in bills:
        for person, cents_ in e['splits'].items():
            share[(person, e['currency'])] = share.get((person, e['currency']), 0) + cents_
    people = {person for person, _ in share}
    total = {p: sum(to_sgd(v, cur) for (p2, cur), v in share.items() if p2 == p)
             for p in people}
    add_row(['What the trip cost each person'], 'title')
    add_row(['Family', 'Person'] + [f"{c} bills" for c in currencies] + ['Total SGD'], 'header')
    for person in sorted(people, key=lambda p: (unit_label(unit(p)), -total[p], name_of(p))):
        add_row([unit_label(unit(person)), name_of(person)]
                + [_number(share[(person, c)]) if share.get((person, c)) else '' for c in currencies]
                + [_number(total[person])])
    add_row(['Total', ''] + [_number(sum(v for (_, c2), v in share.items() if c2 == c))
                             for c in currencies] + [_number(sum(total.values()))], 'total')
    add_row(["Each currency column is in that currency; only the total is in SGD. Totals "
             "converted per person can differ by a few cents from per-family ones above."], 'note')
    return done(max(_SETTLE_WIDTH, 3 + len(currencies)))


# Sheets colours are 0-1 floats. A light grey header, grey notes: readable in print too.
_HEADER_FILL = {"red": 0.91, "green": 0.92, "blue": 0.95}
_NOTE_GREY = {"red": 0.4, "green": 0.4, "blue": 0.4}
_RULE = {"style": "SOLID", "color": {"red": 0.6, "green": 0.6, "blue": 0.6}}


def _settle_format(gid: int, rows: list, styles: dict) -> list[dict]:
    """batchUpdate requests that style the tab from scratch on every write.

    Tables grow and move as bills come in, so formatting fixed to rows by hand would land
    on the wrong rows after the next save. Every write first clears the old formats, then
    styles each row by what it is. Money cells are the float cells (counts are ints), shown
    with two decimals; notes overflow into the empty cells beside them.
    """
    def cells(row, first=0, last=None):
        return {"sheetId": gid, "startRowIndex": row, "endRowIndex": row + 1,
                "startColumnIndex": first, "endColumnIndex": last or len(rows[row])}

    def style(grid, fmt, fields):
        return {"repeatCell": {"range": grid, "cell": {"userEnteredFormat": fmt}, "fields": fields}}

    requests = [
        # Borders are part of userEnteredFormat, so this clears the old rules too.
        style({"sheetId": gid}, {}, "userEnteredFormat"),
        {"updateDimensionProperties": {"range": {"sheetId": gid, "dimension": "COLUMNS",
                                                 "startIndex": 0, "endIndex": 1},
                                       "properties": {"pixelSize": 170}, "fields": "pixelSize"}},
        {"updateDimensionProperties": {"range": {"sheetId": gid, "dimension": "COLUMNS",
                                                 "startIndex": 1, "endIndex": len(rows[0])},
                                       "properties": {"pixelSize": 115}, "fields": "pixelSize"}},
    ]
    for index, row in enumerate(rows):
        kind = styles.get(index)
        width = len([c for c in row if c != '']) and max(i for i, c in enumerate(row) if c != '') + 1
        if kind == 'title':
            size = 14 if index == 0 else 12
            requests.append(style(cells(index, 0, 1), {"textFormat": {"bold": True, "fontSize": size}},
                                  "userEnteredFormat.textFormat"))
        elif kind == 'header' and width:
            requests.append(style(cells(index, 0, width), {
                "textFormat": {"bold": True}, "backgroundColor": _HEADER_FILL,
                "borders": {"bottom": _RULE}}, "userEnteredFormat(textFormat,backgroundColor,borders)"))
        elif kind == 'total' and width:
            requests.append(style(cells(index, 0, width), {
                "textFormat": {"bold": True}, "borders": {"top": _RULE}},
                "userEnteredFormat(textFormat,borders)"))
        elif kind == 'note':
            requests.append(style(cells(index, 0, 1), {
                "textFormat": {"italic": True, "foregroundColor": _NOTE_GREY}},
                "userEnteredFormat.textFormat"))
        for col, value in enumerate(row):
            if isinstance(value, float):
                requests.append(style(cells(index, col, col + 1), {
                    "numberFormat": {"type": "NUMBER", "pattern": "#,##0.00;−#,##0.00"},
                    "horizontalAlignment": "RIGHT"},
                    "userEnteredFormat(numberFormat,horizontalAlignment)"))
    return requests


async def _access_token() -> str | None:
    """Use the runtime identity, or explicit local impersonation; never log tokens."""
    global _token, _token_until
    cloud = os.environ.get("K_SERVICE")
    service_account = os.environ.get("SHEETS_IMPERSONATE_SA")
    if not cloud and not service_account:
        return None
    if _token and time.monotonic() < _token_until:
        return _token
    if cloud:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(_METADATA, params={"scopes": _SCOPE},
                                        headers={"Metadata-Flavor": "Google"})
            # Token endpoint bodies could contain credentials; don't print their content.
            if response.is_error:
                raise RuntimeError(f"Metadata token HTTP {response.status_code}")
            response.raise_for_status()
            data = response.json()
        token, lifetime = data["access_token"], float(data["expires_in"]) - 60
    else:
        executable = shutil.which("gcloud")
        if not executable:
            raise RuntimeError("gcloud not found for Sheets impersonation")
        result = await asyncio.to_thread(subprocess.run, [
            executable, "auth", "print-access-token",
            f"--impersonate-service-account={service_account}", f"--scopes={_SCOPE}",
        ], capture_output=True, text=True)
        if result.returncode or not result.stdout.strip():
            raise RuntimeError("gcloud Sheets impersonation failed")
        token, lifetime = result.stdout.strip().splitlines()[-1], 50 * 60
    if not isinstance(token, str) or not token:
        raise RuntimeError("Sheets identity returned no access token")
    _token, _token_until = token, time.monotonic() + lifetime
    return _token


def _column(n: int) -> str:
    """Sheets column letter for 1-based n (1 → A, 27 → AA)."""
    letters = ''
    while n:
        n, rest = divmod(n - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


async def _write_settle_tab(client, url, trip_id, trip_name, entries, settlements, families, names, now):
    """Write the 'Settle in SGD' tab last, so its failure (a missing tab) never blocks the others."""
    try:
        rates = get_trip_rates(trip_id)
        if rates is None:
            raise RuntimeError("Could not read trip rates")
        rows, styles = settle_sheet(trip_name, entries, settlements, families, names,
                                    {c: r['rate'] for c, r in rates.items()}, now)
        last = _column(len(rows[0]))
        tab = f"'{SETTLE_TAB}'"
        response = await client.put(f"{url}/{tab}!A1:{last}{len(rows)}",
                                    params={"valueInputOption": "RAW"}, json={"values": rows})
        response.raise_for_status()
        # Clear wide, so a trip that loses a currency column leaves nothing stale beside it.
        response = await client.post(f"{url}/{tab}!A{len(rows) + 1}:Z:clear")
        response.raise_for_status()
        if len(rows[0]) < 26:
            response = await client.post(f"{url}/{tab}!{_column(len(rows[0]) + 1)}1:Z{len(rows)}:clear")
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = " ".join(exc.response.text.split())[:300]
        print(f"{SETTLE_TAB} tab not updated for trip {trip_id}: HTTP {exc.response.status_code}: {detail}")
        return
    except Exception as exc:
        print(f"{SETTLE_TAB} tab not updated for trip {trip_id}: {exc}")
        return
    # Formatting is its own step: the figures are already written, so a failure here
    # leaves a correct, plain tab and is only printed.
    try:
        book = url.removesuffix("/values")
        response = await client.get(book, params={"fields": "sheets.properties(sheetId,title)"})
        response.raise_for_status()
        gid = next((s["properties"]["sheetId"] for s in response.json().get("sheets", ())
                    if s["properties"].get("title") == SETTLE_TAB), None)
        if gid is None:
            raise RuntimeError("tab id not found")
        response = await client.post(f"{book}:batchUpdate",
                                     json={"requests": _settle_format(gid, rows, styles)})
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = " ".join(exc.response.text.split())[:300]
        print(f"{SETTLE_TAB} tab not formatted for trip {trip_id}: HTTP {exc.response.status_code}: {detail}")
    except Exception as exc:
        print(f"{SETTLE_TAB} tab not formatted for trip {trip_id}: {exc}")


async def _write_paybacks_tab(client, url, trip_id, trip_name, entries, settlements, families,
                              names, now, unsplit):
    """Write the 'Paybacks' tab in its own try, so a missing tab never blocks the others."""
    try:
        rows = payback_rows(trip_name, entries, settlements, families, names, now, unsplit)
        tab = f"'{PAYBACKS_TAB}'"
        last = _column(_PAYBACKS_WIDTH)
        response = await client.put(f"{url}/{tab}!A1:{last}{len(rows)}",
                                    params={"valueInputOption": "RAW"}, json={"values": rows})
        response.raise_for_status()
        response = await client.post(f"{url}/{tab}!A{len(rows) + 1}:{last}:clear")
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = " ".join(exc.response.text.split())[:300]
        print(f"{PAYBACKS_TAB} tab not updated for trip {trip_id}: HTTP {exc.response.status_code}: {detail}")
    except Exception as exc:
        print(f"{PAYBACKS_TAB} tab not updated for trip {trip_id}: {exc}")


async def refresh_trip_sheet(trip_id: int) -> None:
    """Refresh a configured sheet without ever turning a saved bill into a failure."""
    global _off_printed
    try:
        # Serialize from the reads onward, so a waiting save writes fresh data. Separate
        # Cloud Run instances can still race; the next save reads fresh and corrects it.
        async with _trip_locks.setdefault(trip_id, asyncio.Lock()):
            with get_read_connection() as conn:
                target = trip_sheet_target(conn, trip_id)
                if target is None:
                    return
                families = dict(trip_families(conn, trip_id))
                names = dict(conn.execute(text("SELECT id, display_name FROM participants")).all())
            entries = get_trip_split_entries(trip_id)
            settlements = get_trip_settlements(trip_id)
            unsplit = get_trip_unsplit_entries(trip_id)
            if entries is None or settlements is None or unsplit is None:
                raise RuntimeError("Could not read trip bills or paybacks")
            token = await _access_token()
            if token is None:
                if not _off_printed:
                    print("Trip sheet writes are off here (no Cloud Run identity, no SHEETS_IMPERSONATE_SA).")
                    _off_printed = True
                return
            trip_name, sheet_id = target
            now = get_sgt_now()
            rows = sheet_rows(trip_name, entries, settlements, families, names, now, unsplit)
            url = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values"
            async with httpx.AsyncClient(timeout=20, headers={"Authorization": f"Bearer {token}"}) as client:
                # RAW keeps user text beginning with '=' as text, never executable formulas.
                response = await client.put(f"{url}/A1:J{len(rows)}", params={"valueInputOption": "RAW"},
                                            json={"values": rows})
                response.raise_for_status()
                # Write first, then clear stale trailing rows: a failed write cannot blank the sheet.
                # No tab name selects the first tab, even when its owner renames it.
                response = await client.post(f"{url}/A{len(rows) + 1}:J:clear")
                response.raise_for_status()
                # Summary failures (including a missing tab) cannot block the bill write.
                rows = summary_rows(trip_name, entries, settlements, families, names, now)
                response = await client.put(f"{url}/'Summary'!A1:E{len(rows)}",
                                            params={"valueInputOption": "RAW"}, json={"values": rows})
                response.raise_for_status()
                response = await client.post(f"{url}/'Summary'!A{len(rows) + 1}:E:clear")
                response.raise_for_status()
                await _write_settle_tab(client, url, trip_id, trip_name, entries, settlements,
                                        families, names, now)
                await _write_paybacks_tab(client, url, trip_id, trip_name, entries, settlements,
                                          families, names, now, unsplit)
    except httpx.HTTPStatusError as exc:
        detail = " ".join(exc.response.text.split())[:300]
        print(f"Trip sheet not updated for trip {trip_id}: HTTP {exc.response.status_code}: {detail}")
    except Exception as exc:
        print(f"Trip sheet not updated for trip {trip_id}: {exc}")
