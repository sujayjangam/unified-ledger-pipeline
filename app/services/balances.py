"""Pure trip debt lines: whole cents, separate currencies, no FX or rounding.

Worked out per person first (ADR-0051): every share is a debt from the sharer to whoever
paid, even inside the payer's own family, and opposite debts between the same two people
net out. Paybacks then reduce those debts; any excess is owed back to whoever handed the
money over (ADR-0047). Only at the end are debts rolled up: a family's debts to someone
outside it become one line, while a debt inside a family stays person to person. So each
person's total is fixed by the bills and paybacks; rolling up only groups who hands money
to whom. Before roll-up, cancel person-level loops and shortcut only along existing
rolled debt lines, choosing the fewest payments within a bounded deterministic search.
"""

import datetime
from dataclasses import dataclass, field

from app.services.tg_html import esc, b as bold, i as italic, fold
from app.add_expense import format_money


@dataclass(frozen=True)
class Balances:
    """Remaining debt lines and each person's signed total.

    net:      {currency: {("person", id): cents}}. Plus = is owed, minus = owes. Always per
              person: a family's total is the sum of its members', added up for display.
    lines:    {currency: {(debtor unit, creditor person id): cents}}. The debtor is a family
              when the creditor is outside it, otherwise the person.
    no_payer: the split entries that had no payer recorded. They are left out of `net`, and
              handed back here so the caller can show a warning rather than lose them quietly.
    shortcuts: {currency: tuple of notes} explaining visible moves on the winning path;
               each note is (shown payer, creditor, middle unit, incoming unit, middle id, cents).
    """
    net: dict
    lines: dict
    no_payer: tuple = ()
    # Per currency: (shown payer, creditor, middle unit, incoming unit, middle person, cents).
    shortcuts: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Payment:
    """One repayment: e.g. family T pays person Bob 100 cents on a remaining line."""
    from_unit: object
    to_unit: object
    cents: int


def unit_balances(entries, families: dict, settlements=()) -> Balances:
    """Debts per person from the bills, less paybacks, simplified and rolled up to families.

    Entries contain currency, paid_by and splits ({person id: whole cents}).
    Settlements contain from_id, to_id, cents, currency and optional for_id and bills.
    Keep empty currencies to distinguish settled bills from no bills.
    """
    debts, no_payer, _ = _fold_debts(entries, families, settlements)
    net, lines, shortcuts = {}, {}, {}
    for currency, owed in debts.items():
        owed, notes = _simplify_debts(owed, families)
        if notes:
            shortcuts[currency] = notes
        people: dict = {}
        rolled: dict = {}
        for (debtor, creditor), cents in owed.items():
            people[debtor] = people.get(debtor, 0) - cents
            people[creditor] = people.get(creditor, 0) + cents
            key = (debtor_unit(debtor, creditor, families), creditor)
            rolled[key] = rolled.get(key, 0) + cents
        net[currency] = {("person", pid): cents for pid, cents in people.items() if cents}
        lines[currency] = rolled
    return Balances(net=net, lines=lines, no_payer=tuple(no_payer), shortcuts=shortcuts)


# How many debt states the search may look at, per currency. Measured 2026-11-19 on random
# 10-person trips (10-60 bills): 20,000 states took ~3.7 s and 1,000 ~0.15 s, while 200 took
# ~0.03 s and found within one or two payments of the 20,000 result. /trip_bals works this out
# two or three times per screen, so the bot must stay well under a second.
SIMPLIFY_BUDGET = 200


def _cancel_loops(owed: dict, on_cycle=None) -> dict:
    """Cancel cycles in sorted person/creditor DFS order, optionally reporting each amount."""
    owed = dict(owed)
    while True:
        adjacent = {}
        for debtor, creditor in sorted(owed):
            adjacent.setdefault(debtor, []).append(creditor)
        visited, active, path = set(), {}, []

        def cycle_from(person):
            """Return the first back-edge cycle from this person, or no cycle."""
            if person in active:
                loop = path[active[person]:] + [person]
                return list(zip(loop, loop[1:]))
            if person in visited:
                return None
            visited.add(person)
            active[person] = len(path)
            path.append(person)
            for creditor in adjacent.get(person, ()):
                cycle = cycle_from(creditor)
                if cycle:
                    return cycle
            path.pop()
            del active[person]
            return None

        cycle = None
        for person in sorted(adjacent):
            cycle = cycle_from(person)
            if cycle:
                break
        if not cycle:
            return owed
        amount = min(owed[edge] for edge in cycle)
        if on_cycle is not None:
            on_cycle(cycle, amount)
        for edge in cycle:
            owed[edge] -= amount
            if not owed[edge]:
                del owed[edge]


def _rolled_keys(owed: dict, families: dict) -> set:
    """Count payment lines without merging the underlying people's balances."""
    return {(debtor_unit(u, c, families), c) for u, c in owed}


def _shortcut_moves(owed: dict, families: dict) -> list:
    """Find full shortcuts whose destination already exists in the rolled report."""
    rolled = _rolled_keys(owed, families)
    moves = []
    for (p, c), outgoing in owed.items():
        for (u, receiver), incoming in owed.items():
            if receiver == p and u != c and (debtor_unit(u, c, families), c) in rolled:
                moves.append((min(incoming, outgoing), p, c, u))
    return sorted(moves, key=lambda move: (-move[0], *move[1:]))


def _simplify_path(owed: dict, families: dict) -> tuple:
    """Search loop-normalized states depth first; keep the first best payment count.

    Memoization ignores the path: revisiting identical debts cannot improve the result,
    and keeping the first path also preserves the specified deterministic tie-breaking.
    """
    best = _cancel_loops(owed)
    best_path, best_count = (), len(_rolled_keys(best, families))
    seen = set()
    # An explicit stack avoids depending on Python's recursion limit for shortcut paths.
    pending = [(best, ())]
    while pending and len(seen) < SIMPLIFY_BUDGET:
        state, path = pending.pop()
        state = _cancel_loops(state)
        key = frozenset(state.items())
        if key in seen:
            continue
        seen.add(key)
        count = len(_rolled_keys(state, families))
        if count < best_count:
            best, best_path, best_count = state, path, count
        # Reverse insertion makes the largest shortcut the next DFS branch visited.
        for x, p, c, u in reversed(_shortcut_moves(state, families)):
            child = dict(state)
            for edge in ((u, p), (p, c)):
                child[edge] -= x
                if not child[edge]:
                    del child[edge]
            # Keep both directions until loop cancellation, so its fixed order decides.
            child[(u, c)] = child.get((u, c), 0) + x
            pending.append((child, path + ((x, p, c, u),)))

    return best, best_path


def _simplify_debts(owed: dict, families: dict) -> tuple:
    """Return the winning debts and their visible shortcut notes, in the original order."""
    best, best_path = _simplify_path(owed, families)
    notes = {}
    for x, p, c, u in best_path:
        shown, middle = debtor_unit(u, c, families), debtor_unit(p, c, families)
        if shown == middle:
            continue  # Moving within the same displayed line needs no explanation.
        key = (shown, c, middle, debtor_unit(u, p, families), p)
        notes[key] = notes.get(key, 0) + x
    return best, tuple((*key, cents) for key, cents in
                       sorted(notes.items(), key=lambda item: (-item[1], item[0])))


def _take_pieces(pieces, cents):
    """Remove cents from the front, splitting only the last piece used."""
    taken = []
    while cents:
        path, amount = pieces.pop(0)
        used = min(cents, amount)
        taken.append((path, used))
        if used < amount:
            pieces.insert(0, (path, amount - used))
        cents -= used
    return taken


def _debt_pieces(owed: dict, families: dict) -> dict:
    """Replay the winning search path, retaining original edges behind each cent."""
    _, best_path = _simplify_path(owed, families)
    pieces = {edge: [(edge, cents)] for edge, cents in owed.items()}

    def drop_cycle(cycle, cents):
        for edge in cycle:
            _take_pieces(pieces[edge], cents)

    state = _cancel_loops(owed, drop_cycle)
    # After the first cancellation the used original edges are acyclic. Moves add no
    # original edge, so a concatenated path can never repeat a person.
    for x, p, c, u in best_path:
        incoming = _take_pieces(pieces[(u, p)], x)
        outgoing = _take_pieces(pieces[(p, c)], x)
        joined = pieces.setdefault((u, c), [])
        while incoming:
            left, a = incoming[0]
            right, b = outgoing[0]
            used = min(a, b)
            joined.append((left + right[1:], used))
            _take_pieces(incoming, used)
            _take_pieces(outgoing, used)
        for edge in ((u, p), (p, c)):
            state[edge] -= x
            if not state[edge]:
                del state[edge]
        state[(u, c)] = state.get((u, c), 0) + x
        state = _cancel_loops(state, drop_cycle)
    return {edge: tuple(pieces[edge]) for edge in state}


@dataclass(frozen=True)
class LinePart:
    """One member's cents and immutable bill rows for each hop to the receiver.

    Each row is (transaction_id, for_id, payer_id, cents), in oldest bill order.
    """
    member: int
    cents: int
    hops: tuple


def share_pool(entries, families, settlements) -> tuple[dict, dict]:
    """The debts and open shares that several line_parts calls draw from together (#202).

    Payments saved by one Confirm each pick their own bills. Picking from one pool, a share
    taken by one is gone for the next, so no two paybacks tick the same share.
    """
    debts, _, shares = _fold_debts(tuple(entries), families, settlements)
    return debts, shares


def line_parts(entries, families, settlements, currency, owing_unit, creditor, pool=None):
    """Describe the bills behind one /trip_bals line, or None to save the payback rowless.

    Every line gets its bills, a normal one too (#188, ADR-0064): a direct piece is one hop,
    the member's open shares of the receiver's bills, oldest first. Saving those rows means
    a payback's bills are decided once, on Confirm, instead of being worked out again from
    the current bills on every read. payment_rows takes the members in _pay_back's order
    (beneficiary first, then largest), so the rows clear what a rowless payback would have,
    except where simplifying moved part of a member's debt: the rows clear the line as
    shown, in full, where rowless would follow the raw debts and leave a remainder on it.
    None only when there is no line, or a hop has no bill behind it.

    `pool` (share_pool) is shared with the other payments saved alongside this one: the shares
    used here are taken out of it. Without one, this payment stands alone.
    """
    entries = tuple(entries)
    debts, shares = pool if pool is not None else share_pool(entries, families, settlements)
    pieces = _debt_pieces(debts.get(currency, {}), families)
    selected = [piece for (u, c), edge_parts in pieces.items()
                if c == creditor and debtor_unit(u, c, families) == owing_unit
                for piece in edge_parts]
    if not selected:
        return None
    parts, taken = [], []
    for path, cents in selected:
        hops = []
        for a, b in zip(path, path[1:]):
            left, rows = cents, []
            for entry in entries:
                if entry.get('paid_by') != b or entry['currency'] != currency:
                    continue
                key = (entry.get('transaction_id'), a)
                used = min(left, shares.get(key, 0))
                if used:
                    rows.append((key[0], a, b, used))
                    taken.append((key, used))
                    shares[key] -= used
                    left -= used
                if not left:
                    break
            if left:
                # An owed-back overpayment has no bill: keep the rowless behaviour, and put
                # back what this payment took, so it can't starve the pool's other payments.
                for key, used in taken:
                    shares[key] += used
                return None
            hops.append(tuple(rows))
        parts.append(LinePart(path[0], cents, tuple(hops)))
    return tuple(parts)


def payment_rows(parts, first, clears_cents):
    """Take `first`'s pieces first, then larger member totals; offset every used hop.

    `first` is the giver, or the member named on a payment from outside the owing family
    (for_id), so a part payment clears the same person a line with no shortcut would.

    Within one member, longer chains go first. Erin owes Alice 60 directly and 40 through
    Bob; if a partial 80 paid her direct 60 first, the 20 left through Bob would have no
    Ngs-to-Alice line to ride on (shortcuts only use existing lines), and the report would
    split it into two new lines. Paying the chain first leaves her direct debt, so the rest
    stays one line. Whose debt is cleared is the same either way, so nobody's total moves.
    """
    totals = {}
    for part in parts:
        totals[part.member] = totals.get(part.member, 0) + part.cents
    ordered = sorted(parts, key=lambda part: (
        part.member != first, -totals[part.member], part.member, -len(part.hops)))
    rows = {}
    for part in ordered:
        used = min(clears_cents, part.cents)
        if not used:
            break
        for hop in part.hops:
            left = used
            for transaction_id, for_id, payer_id, cents in hop:
                amount = min(left, cents)
                key = (transaction_id, for_id)
                row = rows.setdefault(key, dict(transaction_id=transaction_id, for_id=for_id,
                                                payer_id=payer_id, cents=0))
                row['cents'] += amount
                left -= amount
                if not left:
                    break
        clears_cents -= used
    return list(rows.values())


def open_bill_shares(entries, families: dict, settlements=()) -> dict:
    """Positive cents still owed on each (transaction_id, person id), in entry order.

    Shares start gross: opposite debts never cancel at bill level. For the Tans (Alice,
    Bob), Lees (Carol, Dave), and Ngs (Erin, Frank), suppose Bob owes Alice 100 for lodging
    and Alice owes Bob 50 for a car. Bob's lodging share starts at 100 although his net
    line is 50. A row paying 100 on that lodging removes its 100 gross cents; only 50
    clears the net line, and the other 50 is owed back to the giver.

    Replay paybacks in the given order through the same netted debts as unit_balances.
    Eligible bill rows reduce only their own shares, at most to zero; missing bills or
    unbalanced offsets clear nothing. Balanced offsets clear middle people's shares
    without moving money, alongside payment of their own debts. An old payback without
    rows reduces the shares of each debtor _pay_back actually cleared, oldest receiver-paid
    bill first (the supplied entry order), in the payback's currency. A family payback
    thus uses the same beneficiary-first order as the balance report. By contrast, a bill
    row for Carol paying Alice on Erin's behalf clears only Erin's named share, never
    Dave's or Frank's.
    """
    _, _, shares = _fold_debts(entries, families, settlements)
    return {key: cents for key, cents in shares.items() if cents > 0}


# Sorts after every real ISO day: a payback with no date replays after all the bills.
_AFTER_ALL_BILLS = "9999-12-31"


def _day(value) -> str:
    """Compare business dates as YYYY-MM-DD text: bills store ISO text, paybacks a DATE.

    A missing date gives "", so an undated bill replays before every payback, the same
    order as before date-ordered replay (#186).
    """
    return str(value)[:10] if value else ""


def _replay_order(entries, settlements):
    """Interleave bills and paybacks so a payback only meets bills dated on or before it.

    A rowless payback replays at its own date. A payback with bill rows already says which
    bills it pays, so it replays no earlier than the latest bill it names: a card dated
    25 Nov that named a bill dated 5 Dec still finds that bill (#186). Bills come first on
    the same day. Both sorts are stable, so bills keep the query's oldest-first order and
    the oldest-bill-first allocation in _fold_debts is unchanged.
    Returns [(settlement index or None for a bill, item)].
    """
    bill_day = {entry.get("transaction_id"): _day(entry.get("date")) for entry in entries}
    bills = sorted(entries, key=lambda entry: _day(entry.get("date")))

    def payback_day(settlement):
        own = _day(settlement.get("date")) or _AFTER_ALL_BILLS
        # A deleted bill isn't in the read, so it has no date to wait for.
        named = [bill_day[row["transaction_id"]] for row in settlement.get("bills") or ()
                 if row["transaction_id"] in bill_day]
        return max([own, *named])

    paybacks = sorted(enumerate(settlements), key=lambda pair: payback_day(pair[1]))
    events, next_bill = [], 0
    for index, settlement in paybacks:
        day = payback_day(settlement)
        while next_bill < len(bills) and _day(bills[next_bill].get("date")) <= day:
            events.append((None, bills[next_bill]))
            next_bill += 1
        events.append((index, settlement))
    events.extend((None, bill) for bill in bills[next_bill:])
    return events


def _fold_debts(entries, families: dict, settlements, history=None, share_log=None):
    """Replay debts and gross shares; accept balanced offsets together or drop them all.

    Bills and paybacks replay in date order (_replay_order, #186): a payback only ever
    clears debts from bills dated on or before it. Before, every bill was added first, so
    a rowless payback was spread over debts that included bills logged after it: a later
    bill took some of its money and an older bill it had paid reopened.

    When supplied, history receives (bill-row amounts, person amounts) for each
    settlement, in input order. Bill-row amounts are for showing which shares are marked
    paid: direct rows report the gross share reduction after its cap, offsets report only
    accepted reductions. Person amounts are what _pay_back really cleared off each person's
    debt to the receiver, after netting, so money owed back to the giver is never in them
    (offset rows are not in them either; they change debts to a middle person). Rowless
    paybacks report the
    net amounts returned by _pay_back. The ordinary three-value return is unchanged.

    When supplied, share_log receives, for each settlement in input order, the cents a
    rowless payback took off each (transaction_id, person) share, or None for a payback
    with bill rows. Only the backfill script reads it (#188): those are the rows that pin
    an old payback to the bills it paid on its own date.
    """
    # Callers may pass iterators; both lists are walked more than once below.
    entries, settlements = list(entries), list(settlements)
    # {currency: {(debtor id, creditor id): cents}}. Between any two people at most one
    # direction is ever stored, because _owe nets each new debt against the opposite one.
    debts: dict = {}
    no_payer = []
    payer_of, currency_of, shares = {}, {}, {}
    replayed = {}  # settlement index -> its history item, put back in input order at the end
    taken = {}  # settlement index -> {share key: cents} for a rowless payback
    for index, item in _replay_order(entries, settlements):
        if index is None:
            entry = item
            if not entry.get("splits"):
                continue
            payer = entry.get("paid_by")
            if payer is None:
                no_payer.append(entry)
                continue
            owed = debts.setdefault(entry["currency"], {})
            transaction_id = entry.get('transaction_id')
            if transaction_id is not None:
                payer_of[transaction_id] = payer
                currency_of[transaction_id] = entry['currency']
            for sharer, cents in entry["splits"].items():
                # Your own share of a bill you paid is nothing owed. Every other share is
                # owed to the payer, whatever family the sharer is in.
                if sharer != payer:
                    _owe(owed, sharer, payer, cents)
                    if transaction_id is not None:
                        shares[(transaction_id, sharer)] = cents
            continue
        settlement = item
        # Observe the existing reductions without feeding display data into the maths.
        row_cleared, old_cleared = {}, {}
        owed = debts.setdefault(settlement["currency"], {})
        if settlement.get('bills'):
            # Each row is capped by what is still open on its own share, before it touches a
            # debt line. Without the cap, a second payback naming the same (already paid)
            # share would spill over onto the person's other bills to the same receiver,
            # instead of being owed back to the giver.
            allocations = []
            direct, offsets = _offset_bills(settlement, payer_of, currency_of, shares, owed)
            for row in offsets:
                payer = payer_of[row['transaction_id']]
                shares[(row['transaction_id'], row['for_id'])] -= row['cents']
                row_cleared[id(row)] = row['cents']
                edge = (row['for_id'], payer)
                owed[edge] -= row['cents']
                if not owed[edge]:
                    del owed[edge]
            for row in direct:
                key = (row['transaction_id'], row['for_id'])
                capped = min(row['cents'], shares.get(key, 0))
                row_cleared[id(row)] = capped
                if capped:
                    shares[key] -= capped
                    allocations.append((row['for_id'], capped))
            # Kept for the paybacks screen: a share can be marked paid in full while the
            # debt behind it was already smaller (an opposite bill netted it), and then the
            # rest is owed back to the giver, not given to the sharer.
            old_cleared = _pay_back(owed, settlement, families, allocations)
        else:
            # Only bills replayed so far are in `owed` and `shares`, so this money can
            # never land on a bill dated after the payback.
            cleared = _pay_back(owed, settlement, families)
            old_cleared = cleared
            took = taken[index] = {}
            for debtor, cents in cleared.items():
                for key in shares:
                    transaction_id, sharer = key
                    if (sharer == debtor and payer_of[transaction_id] == settlement['to_id']
                            and currency_of[transaction_id] == settlement['currency']):
                        used = min(cents, shares[key])
                        shares[key] -= used
                        if used:
                            took[key] = took.get(key, 0) + used
                        cents -= used
                        if not cents:
                            break
        # Validation partitions rows but retains their objects. Map back to original
        # row order, including zero for every ineligible or rejected offset row.
        replayed[index] = (tuple(row_cleared.get(id(row), 0)
                                 for row in settlement.get('bills', ())), old_cleared)
    if history is not None:
        history.extend(replayed[index] for index in range(len(settlements)))
    if share_log is not None:
        share_log.extend(taken.get(index) for index in range(len(settlements)))
    return debts, no_payer, shares


def _eligible_bills(settlement: dict, payer_of: dict, currency_of: dict):
    """Count bills in this currency; other payers need balanced offset validation."""
    for row in settlement['bills']:
        payer = payer_of.get(row['transaction_id'])
        if (payer is not None and payer != row['for_id']
                and currency_of.get(row['transaction_id']) == settlement['currency']):
            yield row


def _offset_bills(settlement, payer_of, currency_of, shares, owed):
    """Check offsets against the pre-payback state, before reducing any share or debt.

    Erin's taxi can be offset only as far as Bob's own debt is cleared on his behalf.
    Check both gross shares and net debts: a bill may still be open even though an
    opposite debt has already reduced what its sharer owes. Sum repeated shares and
    pairs before checking, so two rows cannot both spend the same available cents.
    """
    direct, offsets = [], []
    for row in _eligible_bills(settlement, payer_of, currency_of):
        target = direct if payer_of[row['transaction_id']] == settlement['to_id'] else offsets
        target.append(row)
    # A row whose bill is gone from the bills read (deleted) but was paid by someone other
    # than the receiver was an offset row, and its payer a middle person (ADR-0052). Without
    # this, the middle's own rows would read as a plain payment on their behalf and still
    # clear, and the giver would lose that money unseen. A broken chain fails as a whole.
    broken = {row['payer_id'] for row in settlement['bills']
              if row['transaction_id'] not in payer_of and row.get('payer_id') is not None
              and row['payer_id'] != settlement['to_id']}
    middles = {payer_of[row['transaction_id']] for row in offsets} | broken
    checked = offsets + [row for row in direct if row['for_id'] in middles]
    by_share, by_pair, incoming, outgoing = {}, {}, {}, {}
    for row in checked:
        key = (row['transaction_id'], row['for_id'])
        payer = payer_of[row['transaction_id']]
        pair = (row['for_id'], payer)
        by_share[key] = by_share.get(key, 0) + row['cents']
        by_pair[pair] = by_pair.get(pair, 0) + row['cents']
        incoming[payer] = incoming.get(payer, 0) + row['cents']
        outgoing[row['for_id']] = outgoing.get(row['for_id'], 0) + row['cents']
    valid = (not broken
             and all(cents <= shares.get(key, 0) for key, cents in by_share.items())
             and all(cents <= owed.get(pair, 0) for pair, cents in by_pair.items())
             and all(incoming.get(m, 0) <= outgoing.get(m, 0) for m in middles))
    if not valid:
        # Bob's dinner cannot be paid on his behalf if Erin's taxi offset is invalid.
        # Leave both open; unused money becomes owed back to the giver.
        return [row for row in direct if row['for_id'] not in middles], []
    return direct, offsets


def _owe(owed: dict, debtor: int, creditor: int, cents: int) -> None:
    """Add "debtor owes creditor cents", netted against anything owed the other way.

    Bob owes Alice 100 for the airbnb and Alice owes Bob 50 for the car: one debt, Bob owes
    Alice 50. Netting only between the same two people keeps each person's total unchanged.
    """
    left = owed.pop((debtor, creditor), 0) - owed.pop((creditor, debtor), 0) + cents
    if left > 0:
        owed[(debtor, creditor)] = left
    elif left < 0:
        owed[(creditor, debtor)] = -left


def _pay_back(owed: dict, settlement: dict, families: dict, allocations=None) -> dict:
    """Take one payback off the line it pays, person by person.

    The line is "the beneficiary's unit owes the receiver": the beneficiary is for_id on a
    payment made on someone's behalf (ADR-0047), otherwise whoever handed the money over.
    A family line is the sum of its members' debts to the receiver, so the payback clears
    the beneficiary's own debt first, then the other members', largest first, ties to the
    lowest id. That only decides whose name is under the family; the family total is the same.
    A payback with bill rows passes `allocations` instead: [(person id, cents)], already
    capped by each named share (see _fold_debts), and each clears only that person's line
    to the receiver. Anything left over is owed back to whoever handed the money over.
    Return {debtor id: cents cleared} so old paybacks use this same order when allocated
    to bills.
    """
    giver, receiver = settlement["from_id"], settlement["to_id"]
    if allocations is None:
        beneficiary = settlement.get("for_id")
        beneficiary = giver if beneficiary is None else beneficiary
        unit = debtor_unit(beneficiary, receiver, families)
        members = [debtor for debtor, creditor in owed
                   if creditor == receiver and debtor_unit(debtor, receiver, families) == unit]
        members.sort(key=lambda debtor: (debtor != beneficiary, -owed[(debtor, receiver)], debtor))
        allocations = [(debtor, settlement['cents']) for debtor in members]
    left = settlement["cents"]
    cleared_by = {}
    for debtor, cents in allocations:
        cleared = min(left, cents, owed.get((debtor, receiver), 0))
        if not cleared:
            continue
        owed[(debtor, receiver)] -= cleared
        if not owed[(debtor, receiver)]:
            del owed[(debtor, receiver)]
        left -= cleared
        cleared_by[debtor] = cleared_by.get(debtor, 0) + cleared
    if left:
        # A payment on someone's behalf still returns excess to whoever handed it over.
        _owe(owed, receiver, giver, left)
    return cleared_by


def debtor_unit(debtor: int, creditor: int, families: dict) -> tuple:
    """Who a debt is shown and paid as: the debtor's family when the creditor is outside it,
    otherwise the debtor in person. Rolled up where possible (ADR-0051).

    Lee's Carol owes Alice (a Tan): ("family", "Lee"). Bob owes Alice, both Tans:
    ("person", Bob), since a family can't owe its own member.
    """
    unit = unit_of(debtor, families)
    return unit if unit != unit_of(creditor, families) else ("person", debtor)


def unit_of(participant_id: int, families: dict) -> tuple:
    """The unit a person settles in: their family, or themselves when they have none.

    `families` maps participant id -> family label for one trip (`trip_members.family`).
    A unit is a small tuple so a family and a person can never be mixed up, even if a family
    were labelled "7":  ("family", "Tan")  or  ("person", 7).
    For example, Bob in T owes through ("family", "T"), but his credit uses his person
    key. Without a label both debt and credit use ("person", id), so they net naturally.
    """
    family = families.get(participant_id)
    return ("family", family) if family else ("person", participant_id)


# --- Words for people to read. ---

def trip_payments(entries, families: dict, settlements=()) -> list[tuple[str, Payment]]:
    """Number currencies alphabetically, then largest first within each one.

    Ties go by debtor (families before people, then label or id), then creditor id, so the
    numbers never depend on the order the bills were logged in.
    """
    result = unit_balances(entries, families, settlements)
    return [(currency, Payment(debtor, ("person", creditor), cents)) for currency in sorted(result.lines)
            for (debtor, creditor), cents in sorted(result.lines[currency].items(),
                key=lambda item: (-item[1], item[0][0][0], str(item[0][0][1]), item[0][1]))]


def debts_before_simplifying(entries, families: dict, settlements=()) -> dict:
    """Each person's debt to each other person, as the bills and paybacks leave it.

    {currency: {(debtor id, creditor id): cents}}: the same replay unit_balances starts
    from, before loops cancel, shortcuts move a debt or families roll up. Between two people
    in one currency only one direction is ever kept. Display only (the sheet shows it beside
    the simplified payments, so people can see where those came from); never pay from it.
    """
    debts, _, _ = _fold_debts(entries, families, settlements)
    return {currency: {edge: cents for edge, cents in owed.items() if cents}
            for currency, owed in debts.items()}

NO_SPLITS_LINE = "No split entries on this trip yet."
NO_PAYER_LINE = "⚠️ {count} split {entries} no payer recorded, so {they} not counted."


def unit_name(unit, names: dict) -> str:
    """Name a family or person without markup or losing an unknown person's id."""
    kind, value = unit
    if kind == 'person':
        # A sharer missing from the directory should never happen (a foreign key requires the
        # row), but a balance must not vanish because a name couldn't be looked up.
        return names.get(value, f"Person #{value}")
    # A one-word label is a surname, so it reads better as "Tan family". A longer label
    # ("Alice and Bob", "Tan family") is already a phrase and is shown as stored.
    return f"{value} family" if len(value.split()) == 1 else value


def _says(name: str, cents: int, currency: str, *, html=False) -> str:
    """Use words for the sign; family credit is a summary, not a new payment line."""
    name = esc(name) if html else name
    amount = format_money(abs(cents), currency)
    amount = bold(amount) if html else amount
    if cents > 0:
        return f"{name} is owed {amount}"
    if cents < 0:
        return f"{name} owes {amount}"
    return f"{name} is settled"


def balance_currencies(entries, settlements, payments) -> list[str]:
    """Keep settled and payerless split currencies visible, ordered alphabetically."""
    return sorted({e['currency'] for e in entries if e.get('splits')}
                  | {s['currency'] for s in settlements} | {c for c, _ in payments}
                  # Supplied money is in SGD even on a trip with no SGD bill (#200).
                  | {s['supplied_currency'] for s in settlements if s.get('supplied_payment_id')})


def default_balance_currency(currencies, payments):
    """Open the busiest currency, with alphabetical ties including settled trips."""
    return min(currencies, key=lambda c: (-sum(cur == c for cur, _ in payments), c), default=None)


def trip_balance_lines(entries, names: dict, families: dict, settlements=(), currency=None, *, html=False) -> list[str]:
    """Build family totals and internal debts; opt into HTML at the Telegram boundary."""
    entries, settlements = tuple(entries), tuple(settlements)
    result = unit_balances(entries, families, settlements)
    payments = trip_payments(entries, families, settlements)
    currencies = balance_currencies(entries, settlements, payments)
    currency = currency if currency in currencies else default_balance_currency(currencies, payments)
    lines = []
    if currency:
        position = f" · {currencies.index(currency) + 1} of {len(currencies)}" if len(currencies) > 1 else ''
        lines = [esc(currency + position) if html else currency + position, '']
        display = {}
        # Roll up only for display. A family can total zero while members still owe
        # each other; its payment count must still come from the per-person maths.
        for (_, pid), cents in result.net.get(currency, {}).items():
            unit = unit_of(pid, families)
            display[unit] = display.get(unit, 0) + cents
        for unit in sorted(display, key=lambda u: (u[0], unit_name(u, names).lower())):
            lines.append(_says(unit_name(unit, names), display[unit], currency, html=html))
        # A family's net hides debts between its own members; expose the existing
        # person-to-person payments without changing family totals or payment counts.
        internal = []
        for cur, payment in payments:
            if cur != currency or payment.from_unit[0] != 'person' or payment.to_unit[0] != 'person':
                continue
            family = unit_of(payment.from_unit[1], families)
            if family[0] == 'family' and family == unit_of(payment.to_unit[1], families):
                internal.append((unit_name(payment.from_unit, names),
                                 unit_name(payment.to_unit, names), payment.cents))
        for debtor, creditor, cents in sorted(internal, key=lambda item: (-item[2], item[0], item[1])):
            amount = format_money(cents, currency)
            lines.append(f"{esc(debtor) if html else debtor} owes {esc(creditor) if html else creditor} "
                         f"{bold(amount) if html else amount}")
        k = sum(c == currency for c, _ in payments)
        m = sum(s['currency'] == currency for s in settlements)
        summary = f"{k} payment{'s' if k != 1 else ''} to settle" if k else 'Everyone is settled.'
        if m:
            summary += f" · {m} payback{'s' if m != 1 else ''}"
        lines += ['', italic(summary) if html else summary]
    if not any(e.get('splits') for e in entries):
        lines.append(NO_SPLITS_LINE)
    if result.no_payer:
        count = len(result.no_payer)
        lines += ['', NO_PAYER_LINE.format(count=count, entries='entry has' if count == 1 else 'entries have',
                                           they='it is' if count == 1 else 'they are')]
    if html:
        lines = [italic(line) if line.startswith('⚠️') else line for line in lines]
    return lines


def payment_display(payments, names: dict, currency: str, *, html=False):
    """Return receiver-grouped lines and (global number, payment, body line index).

    Keep ordering and line positions together so truncation cannot expose a button for
    a hidden payment. Numbers still refer to the original list across all currencies.
    """
    groups = {}
    for number, (cur, payment) in enumerate(payments, 1):
        if cur == currency:
            groups.setdefault(payment.to_unit, []).append((number, payment))
    lines, positions = [], []
    for receiver in sorted(groups, key=lambda unit: (
            -sum(p.cents for _, p in groups[unit]), unit_name(unit, names).casefold())):
        group = groups[receiver]
        name = unit_name(receiver, names)
        amount = format_money(sum(p.cents for _, p in group), currency)
        lines += ['', f"{bold(name) if html else name} is owed {bold(amount) if html else amount}"]
        for number, payment in sorted(group, key=lambda item: (
                -item[1].cents, unit_name(item[1].from_unit, names).casefold())):
            payer = unit_name(payment.from_unit, names)
            positions.append((number, payment, len(lines)))
            lines.append(f"  · {format_money(payment.cents, currency)} from {esc(payer) if html else payer}")
    return lines, positions


def trip_payment_lines(entries, names: dict, families: dict, currency: str, settlements=(), *, html=False) -> list[str]:
    """List payments and shortcuts, plain by default for non-Telegram callers."""
    entries, settlements = tuple(entries), tuple(settlements)
    lines, _ = payment_display(trip_payments(entries, families, settlements), names, currency, html=html)
    notes = []
    result = unit_balances(entries, families, settlements)
    for shown, creditor, middle, incoming, person, cents in result.shortcuts.get(currency, ()):
        amount = format_money(cents, currency)
        payer = '' if incoming == shown else unit_name(incoming, names) + ' '
        notes.append(f"💡 {unit_name(shown, names)} pays {unit_name(('person', creditor), names)} the {amount} "
                     f"{unit_name(middle, names)} owes, and {payer}pays "
                     f"{unit_name(('person', person), names)} {amount} less.")
    return lines + ([fold('\n'.join(notes))] if html and notes else notes)


def payment_button_label(payment, currency, names) -> str:
    """Fit Telegram's label budget by shortening names before touching money."""
    left, right = unit_name(payment.from_unit, names), unit_name(payment.to_unit, names)
    amount = format_money(payment.cents, currency)
    budget = 64 - len(f"✅  →  · {amount}")
    a, b = len(left), len(right)
    while a + b > budget:
        if a >= b:
            a -= 1
        else:
            b -= 1

    def shortened(name, size):
        """Reserve the final character for an ellipsis only when needed."""
        return name if len(name) <= size else name[:max(0, size - 1)] + '…'

    return f"✅ {shortened(left, a)} → {shortened(right, b)} · {amount}"


def _day_month(value) -> str:
    """"21 Nov" from a date, or from the ISO text a bill's date is stored as.

    transactions.date is TEXT (YYYY-MM-DD, docs/SCHEMA.md) while settlements.date is DATE,
    so both reach the paybacks screen. Tests built bills with real dates, which hid this
    until a payback named its bills in production. Text that isn't a date is shown as it
    is, never an error, so one odd row can't take the whole screen down.
    """
    if isinstance(value, str):
        try:
            value = datetime.date.fromisoformat(value)
        except ValueError:
            return value
    return f"{value.day} {value:%b}"


def _bill_label(entry) -> str:
    """Keep a short bill description, cutting at a word boundary where possible."""
    if entry is None:
        # A deleted bill drops out of the bills read, but its payback row is kept.
        return 'a deleted bill'
    # The description is the raw message (ADR-0008), so it can be long or span lines.
    label = ' '.join((entry.get('description') or '').split())
    if len(label) > 24:
        head = label[:24]
        if not label[24].isspace() and ' ' in head:
            head = head.rsplit(' ', 1)[0]
        label = head.rstrip() + '…'
    return label


def behalf_totals(entries, families, settlements, currency, sources=None) -> tuple[dict, dict]:
    """Actual help to other units and individual relatives, never new debts.

    Replay oldest-first, including the caller's tie order, so later payments cannot
    claim already cleared shares. Own-family totals exclude the giver. A `sources` dict, if
    given, is filled with {(giver, family unit): [1-based payback numbers]} for the help to
    other units, numbered in the order of `settlements`.
    """
    entries, settlements = tuple(entries), tuple(settlements)
    history = []
    _fold_debts(entries, families, settlements, history)
    bills = {e.get('transaction_id'): e for e in entries}
    behalf, own = {}, {}
    for number, (s, (row_amounts, old_amounts)) in enumerate(zip(settlements, history), start=1):
        if s['currency'] != currency:
            continue
        # helped: {person id: cents} of this payback that really went to that person's
        # benefit. It starts from what the maths really took off each person's debt to the
        # receiver (old_amounts), never the gross share: if an opposite bill had already made
        # the debt smaller, the rest is owed back to the giver and helped nobody. Offset rows
        # then move the rest (below).
        helped = dict(old_amounts)
        for row, cents in zip(s.get('bills') or (), row_amounts):
            entry = bills.get(row['transaction_id'])
            # An offset row (a bill the receiver didn't pay) belongs to a shortened line,
            # a 💡 shortcut: the giver pays the receiver what a middle person owes, and
            # the middle is owed that much less by the row's sharer (ADR-0052). The sharer
            # gains it, and the middle gave it up, having gained the same on the
            # receiver's side: nobody outside the chain was paid for.
            bill_payer = row.get('payer_id') or (entry or {}).get('paid_by')
            if cents and bill_payer is not None and bill_payer != s['to_id']:
                helped[row['for_id']] = helped.get(row['for_id'], 0) + cents
                helped[bill_payer] = helped.get(bill_payer, 0) - cents
        # Rolled up per family, the way the help is talked about ("Carol paid for the Lees").
        # This explains help already given, and is never another ledger debt. Comparing
        # family units also leaves out a parent paying their own child's share.
        giver_unit = unit_of(s['from_id'], families)
        by_unit = {}
        for pid, cents in helped.items():
            unit = unit_of(pid, families)
            by_unit[unit] = by_unit.get(unit, 0) + cents
        for unit, cents in by_unit.items():
            if cents > 0 and unit != giver_unit:
                key = (s['from_id'], unit)
                behalf[key] = behalf.get(key, 0) + cents
                if sources is not None:
                    sources.setdefault(key, []).append(number)
        for pid, cents in helped.items():
            # Supplied money (#200) came from someone else, so the relative whose name is on
            # the payback helped nobody: supplied_totals says who did.
            if (cents > 0 and pid != s['from_id'] and unit_of(pid, families) == giver_unit
                    and not s.get('supplied_payment_id')):
                key = (s['from_id'], pid)
                own[key] = own.get(key, 0) + cents
    return behalf, own


def supplied_totals(families, settlements, currency) -> tuple[dict, dict, dict]:
    """Money supplied for a family's "All in SGD" line by someone outside it (#200).

    Those paybacks are saved as the family paying, so behalf_totals rightly finds no help in
    them; this is the separate record of whom the family pays back. Kept apart from
    behalf_totals because the Settle in SGD tab subtracts that from what each family gave.
    Returns (other, own, sources) in behalf_totals' shapes: {(supplier, family unit): cents},
    {(supplier, relative): cents}, and {(supplier, family unit): [1-based payback numbers]}.
    """
    other, own, sources, seen = {}, {}, {}, set()
    for number, s in enumerate(settlements, start=1):
        record = s.get('supplied_payment_id')
        if not record or s['supplied_currency'] != currency:
            continue
        giver, person = s['supplied_by_id'], s['supplied_for_id']
        unit = unit_of(person, families)
        inside = unit == unit_of(giver, families)
        if not inside:
            sources.setdefault((giver, unit), []).append(number)
        # One record pays for several paybacks: count its money once.
        if record not in seen:
            seen.add(record)
            totals, key = (own, (giver, person)) if inside else (other, (giver, unit))
            totals[key] = totals.get(key, 0) + s['supplied_cents']
    return other, own, sources


def trip_payback_lines(entries, names: dict, families: dict, currency: str, settlements=(), *, html=False) -> list[str]:
    """Explain actual cleared shares and outside-family help, without creating debts.

    The reader supplies oldest-first paybacks, including its tie order. Replay in that
    order so a later payment cannot claim shares an earlier payment already cleared.
    """
    entries, settlements = tuple(entries), tuple(settlements)
    history = []
    _fold_debts(entries, families, settlements, history)
    bills = {e.get('transaction_id'): e for e in entries}
    lines = []
    behalf, _ = behalf_totals(entries, families, settlements, currency)
    for key, cents in supplied_totals(families, settlements, currency)[0].items():
        behalf[key] = behalf.get(key, 0) + cents
    text = esc if html else str
    strong = bold if html else str
    for s, (row_amounts, old_amounts) in zip(settlements, history):
        if s['currency'] != currency:
            continue
        giver = unit_name(('person', s['from_id']), names)
        receiver = unit_name(('person', s['to_id']), names)
        beneficiary = s.get('for_id')
        unit = debtor_unit(beneficiary, s['to_id'], families) if beneficiary is not None else None
        note = (f" on behalf of {unit_name(unit, names)}" if unit is not None
                and debtor_unit(s['from_id'], s['to_id'], families) != unit else '')
        handed = (f" (as {format_money(s['paid_cents'], s['paid_currency'])})"
                  if s.get('paid_currency', currency) != currency else '')
        when = f", {_day_month(s['date'])}" if s.get('date') else ''
        if s.get('supplied_payment_id'):
            when += f", with {unit_name(('person', s['supplied_by_id']), names)}'s money"
        payment = f"{giver} paid {receiver} {format_money(s['cents'], currency)}"
        lines.append(f"• {strong(payment)}{text(note + handed + when)}")
        details = []
        if s.get('bills'):
            for row, cents in zip(s['bills'], row_amounts):
                entry = bills.get(row['transaction_id'])
                bill_date = entry.get('date') if entry else None
                when = f" ({_day_month(bill_date)})" if bill_date else ''
                # The bill line shows the share marked paid, which is what the bill list
                # and the settle card count.
                amount = format_money(cents, currency) if cents else 'nothing cleared'
                person = unit_name(('person', row['for_id']), names)
                details.append(f'    {person}\'s share of "{_bill_label(entry)}"{when}: {amount}')
        else:
            for pid, cents in old_amounts.items():
                details.append(f"    {unit_name(('person', pid), names)}: "
                             f"{format_money(cents, currency)} (no bill record)")
            if not old_amounts:
                details.append('    (no bill record)')
        lines.extend([fold('\n'.join(line[4:] for line in details))] if html and details else details)
    if behalf:
        lines += ['', strong("Paid on someone else's behalf:")]
        for (giver, unit), cents in behalf.items():
            lines.append(text(f"• {unit_name(('person', giver), names)} paid {format_money(cents, currency)} "
                         f"for {unit_name(unit, names)}"))
        note = '(Not in the balances: settle these between you.)'
        lines.append(italic(note) if html else note)
    return lines
