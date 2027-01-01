"""Paybacks: validate money, write one record, and build plain-text cards."""
import re
from contextlib import nullcontext

from sqlalchemy import text

from app.services.tg_html import esc, b as bold, i as italic
from app.add_expense import dollars_to_cents, format_cents
from app.database import get_connection
from app.services.currencies import ISO_4217


def add_settlement(*, from_id, to_id, clears_amount, clears_currency, paid_amount,
                   paid_currency, date, source, idempotency_key, trip_id=None,
                   entered_by_participant_id=None, note=None, for_id=None, bills=(),
                   fx_rate=None, fx_rate_date=None, fx_source=None, needs_statement_check=False,
                   supplied_payment_id=None, conn=None) -> bool:
    """Insert once, returning False for a retry already saved; database errors propagate.

    Callers supply decimal amounts, as text where possible. Both pass through the same
    cents conversion as expenses, so the loader and the bot cannot round differently.
    Bill-row cents are whole cents computed from stored shares, never typed money, so
    they do not pass through dollars_to_cents. Only receiver-paid rows use the cash amount;
    balanced offset rows clear middle people's bills without moving money. payer_id is
    validation metadata only and is never stored. Excess cash remains an overpayment.
    supplied_payment_id links to who supplied the money (add_supplied_payment), if not from_id.
    With `conn`, the caller owns the transaction and commits, so several paybacks save together.
    """
    clears_cents = dollars_to_cents(clears_amount)
    paid_cents = dollars_to_cents(paid_amount)
    # Partial provenance cannot explain a conversion later; reject before any I/O.
    fx_values = (fx_rate, fx_rate_date, fx_source)
    if any(v is not None for v in fx_values) and not all(v is not None for v in fx_values):
        raise ValueError("Set all three FX values together")
    if from_id == to_id or for_id == to_id:
        raise ValueError("A payback needs two different people")
    if clears_currency == paid_currency and clears_cents != paid_cents:
        raise ValueError("Amounts in the same currency must match")
    bills = tuple(bills)
    seen = set()
    for bill in bills:
        if not isinstance(bill['cents'], int) or isinstance(bill['cents'], bool) or bill['cents'] <= 0:
            raise ValueError("Bill cents must be positive whole cents")
        key = (bill['transaction_id'], bill['for_id'])
        if key in seen:
            raise ValueError("A bill share cannot appear twice")
        seen.add(key)
    # Offsets move no money: each middle's bills are covered by clearing their debts.
    # Missing payer_id keeps typed paybacks on the receiver's bills as before.
    by_payer, by_member = {}, {}
    for bill in bills:
        payer = bill.get('payer_id', to_id)
        if payer == bill['for_id']:
            raise ValueError("A bill payer cannot owe their own share")
        by_payer[payer] = by_payer.get(payer, 0) + bill['cents']
        by_member[bill['for_id']] = by_member.get(bill['for_id'], 0) + bill['cents']
    if any(cents > by_member.get(payer, 0) for payer, cents in by_payer.items()
           if payer != to_id):
        raise ValueError("Offset rows exceed the middle person's cleared shares")
    if by_payer.get(to_id, 0) > clears_cents:
        raise ValueError("Bill shares exceed the amount cleared")
    params = dict(for_id=for_id, trip_id=trip_id, from_id=from_id, to_id=to_id, clears_cents=clears_cents,
                  clears_currency=clears_currency, paid_cents=paid_cents,
                  paid_currency=paid_currency, date=date, source=source, note=note,
                  entered_by_participant_id=entered_by_participant_id, idempotency_key=idempotency_key,
                  fx_rate=fx_rate, fx_rate_date=fx_rate_date, fx_source=fx_source,
                  needs_statement_check=needs_statement_check, supplied_payment_id=supplied_payment_id)
    own = conn is None
    with (get_connection() if own else nullcontext(conn)) as conn:
        result = conn.execute(text('''
            INSERT INTO settlements (
                trip_id, from_participant_id, to_participant_id, for_participant_id, clears_cents, clears_currency,
                paid_cents, paid_currency, date, source, note, entered_by_participant_id, idempotency_key,
                fx_rate, fx_rate_date, fx_source, needs_statement_check, supplied_payment_id
            ) VALUES (
                :trip_id, :from_id, :to_id, :for_id, :clears_cents, :clears_currency,
                :paid_cents, :paid_currency, :date, :source, :note, :entered_by_participant_id, :idempotency_key,
                :fx_rate, :fx_rate_date, :fx_source, :needs_statement_check, :supplied_payment_id
            ) ON CONFLICT (idempotency_key) DO NOTHING RETURNING id
        '''), params)
        inserted = result.rowcount == 1
        if inserted and bills:
            settlement_id = result.scalar_one()
            # A saved retry must not attach rows again; both inserts commit together.
            conn.execute(text('''
                INSERT INTO settlement_bills (settlement_id, transaction_id, for_participant_id, cents)
                VALUES (:settlement_id, :transaction_id, :for_id, :cents)
            '''), [dict(settlement_id=settlement_id, transaction_id=bill['transaction_id'],
                       for_id=bill['for_id'], cents=bill['cents']) for bill in bills])
        if own:
            conn.commit()
    return inserted


def add_supplied_payment(*, trip_id, supplied_by_id, for_id, to_id, cents, currency, date,
                         idempotency_key, conn, entered_by_participant_id=None) -> int:
    """Record who supplied the money for a family's paybacks, and return the record's id (#200).

    The paybacks themselves are saved as the owing family paying, so balances never read this.
    It only says whom the family pays back outside the bot. It always shares the caller's
    transaction with the paybacks that link to it: saved apart, a half-finished card redone
    after a restart would record the same money twice. A retry finds it again by its key.
    """
    if type(cents) is not int or cents <= 0:
        raise ValueError("Supplied money must be positive whole cents")
    if supplied_by_id in (for_id, to_id):
        raise ValueError("Supplied money needs different people")
    found = conn.execute(text('''
        INSERT INTO supplied_payments (
            trip_id, supplied_by_participant_id, for_participant_id, to_participant_id,
            cents, currency, date, entered_by_participant_id, idempotency_key
        ) VALUES (
            :trip_id, :supplied_by_id, :for_id, :to_id,
            :cents, :currency, :date, :entered_by_participant_id, :idempotency_key
        ) ON CONFLICT (idempotency_key) DO NOTHING RETURNING id
    '''), dict(trip_id=trip_id, supplied_by_id=supplied_by_id, for_id=for_id, to_id=to_id,
              cents=cents, currency=currency, date=date, idempotency_key=idempotency_key,
              entered_by_participant_id=entered_by_participant_id)).scalar_one_or_none()
    if found is None:
        found = conn.execute(text("SELECT id FROM supplied_payments WHERE idempotency_key = :key"),
                             dict(key=idempotency_key)).scalar_one()
    return found


def is_overpayment(clears_cents: int, suggested_cents: int) -> bool:
    """The warning compares the debt cleared, never the other currency handed over."""
    return clears_cents > suggested_cents


def _family_label(family: str) -> str:
    """"Lee family" for a one-word label; a longer label ("Cedar Grove") is shown as it is."""
    return f"{family} family" if len(family.split()) == 1 else family


def _beneficiary_label(card: dict) -> str:
    """Whose debt a payback made on someone else's behalf pays: their family, else the person."""
    family = card.get('family')
    return _family_label(family) if family else card['names'][card['for_id']]


def payback_default_note(card: dict) -> str:
    """The note a "Mark paid" payback is saved with, since nobody typed anything for it.

    It names the giver, and whose debt it paid when that was someone else's
    ("Bob (for Lee family)"), the same words the card's From line uses. Chosen by
    the owner on 2026-11-22 so every payback has a note; a typed settle's note is its
    message instead.
    """
    giver = card['names'][card['from_id']]
    if card.get('for_id') is None:
        return giver
    return f"{giver} (for {_beneficiary_label(card)})"


def settlement_card_text(card: dict, *, html=False) -> str:
    """Show both agreed amounts, the people, and an explicit warning for an overpayment."""
    payer = card['names'].get(card['from_id'], "Choose who paid")
    family = card.get('family')
    from_line = payer
    if card.get('for_id') is not None:
        from_line += f", on behalf of {_beneficiary_label(card)}"
    elif family:
        from_line += f" ({_family_label(family)})"
    lines = ["💸 Payback", f"Trip: {card['trip_name']}", f"From: {from_line}",
             f"To: {card['names'][card['to_id']]}",
             f"Clears: {format_cents(card['clears_cents'])} {card['clears_currency']}",
             f"Paid: {format_cents(card['paid_cents'])} {card['paid_currency']}",
             f"Date: {card['date'].day} {card['date']:%b}"]
    if is_overpayment(card['clears_cents'], card['suggested_cents']):
        lines.append(f"⚠️ This is more than the {format_cents(card['suggested_cents'])} "
                     f"{card['clears_currency']} owed. The extra will be owed back to {payer}.")
    if html:
        lines = [bold(line) if n == 0 else italic(line) if line.startswith('⚠️') else
                 esc(line.split(': ', 1)[0]) + ': ' + bold(line.split(': ', 1)[1])
                 if n in (4, 5) else esc(line) for n, line in enumerate(lines)]
    return "\n".join(lines)


def parse_settlement_amount(value: str, default_currency: str, currencies) -> tuple[int, str]:
    """Read only a number and optional currency; never send a payback reply to the model."""
    # Rupiah amounts are big, so people type "600,000". Commas are only thousands
    # separators here (never a decimal point), so dropping them is safe.
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([A-Za-z]{3})?\s*", value.replace(",", ""))
    if not match:
        raise ValueError("Use an amount such as 250000 or 50 SGD")
    currency = (match[2] or default_currency).upper()
    # Any real currency is fine (INR, IDR, ...). A code already used on the trip is always
    # accepted too, so an unusual one in the bills can never be refused here.
    if currency not in ISO_4217 and currency not in currencies:
        raise ValueError(f"{currency} isn't a currency code. Use one like SGD, IDR or INR.")
    return dollars_to_cents(match[1]), currency


def change_settlement_amount(card: dict, value: str, side: str) -> dict:
    """Return a changed copy, keeping same-currency sides equal without guessing an FX rate."""
    cents, currency = parse_settlement_amount(value, card[f'{side}_currency'], card['currencies'])
    changed = dict(card)
    if side == "clears":
        # A suggestion is denominated in one debt currency. Changing that would clear a
        # different debt and make the overpayment warning meaningless.
        if currency != card['clears_currency']:
            raise ValueError(f"Use {card['clears_currency']} for the amount it clears")
        changed['clears_cents'] = cents
        if card['paid_currency'] == currency:
            changed['paid_cents'] = cents
    else:
        changed.update(paid_cents=cents, paid_currency=currency)
        if currency == card['clears_currency']:
            changed['clears_cents'] = cents
    return changed
