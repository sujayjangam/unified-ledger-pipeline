"""SGD reports and cards with fictional members and fully stubbed I/O."""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from app.services.tg_html import to_plain, visible_len

import pytest

import app.bot_core as bot
from app.add_expense import dollars_to_cents
from app.services.balances import (
    behalf_totals, open_bill_shares, payment_rows, supplied_totals, trip_payments,
)
from app.services.trips import Trip
from test_bot_core import ALICE, _context, _update
from test_trip_bals import _buttons, _tap

DAY = date(2026, 6, 5)
TRIP = Trip(7, 'Island trip', DAY, DAY, (1, 2, 3), ((1, 'Tan'), (2, 'Tan'), (3, 'Lee')))
ROW = dict(rate=Decimal(100), rate_date=DAY, source='frankfurter', set_by_participant_id=None)


@pytest.fixture
def sgd(monkeypatch, directory):
    entries = [dict(transaction_id='a', date=DAY, currency='SGD', paid_by=3, splits={1: 1000}),
               dict(transaction_id='b', date=DAY, currency='IDR', paid_by=3, splits={1: 20000}),
               dict(transaction_id='c', date=DAY, currency='USD', paid_by=1, splits={3: 20})]
    rates = {'IDR': dict(ROW), 'USD': dict(ROW, rate=Decimal('.5'))}
    monkeypatch.setattr(bot, 'authorize', AsyncMock(return_value=directory))
    monkeypatch.setattr(bot, '_load_directory', MagicMock(side_effect=AssertionError('No directory on taps')))
    monkeypatch.setattr(bot, '_load_bals_trip', MagicMock(return_value=TRIP))
    monkeypatch.setattr(bot, 'get_trip_split_entries', MagicMock(return_value=entries))
    monkeypatch.setattr(bot, 'get_trip_settlements', MagicMock(return_value=[]))
    monkeypatch.setattr(bot, 'get_trip_rates', MagicMock(side_effect=lambda _: rates.copy()))
    monkeypatch.setattr(bot, 'get_sgt_now', lambda: SimpleNamespace(date=lambda: DAY))
    monkeypatch.setattr(bot, 'reference_rate', AsyncMock(return_value=None))
    monkeypatch.setattr(bot, 'upsert_trip_rate', MagicMock(return_value=True))
    monkeypatch.setattr(bot, 'add_settlement', MagicMock(return_value=True))
    # Ids from 90, one per record, like the database's identity column.
    monkeypatch.setattr(bot, 'add_supplied_payment', MagicMock(return_value=90))
    monkeypatch.setattr(bot, 'get_connection', MagicMock())
    monkeypatch.setattr(bot, '_refresh_saved_trip_sheet', AsyncMock())
    monkeypatch.setattr(bot, 'extract_transactions', AsyncMock(side_effect=AssertionError('No model')))
    return entries, rates


def context_for(directory):
    context = _context()
    context.user_data['bals_reports'] = {10: directory}
    context.bot.id = 900
    context.bot.delete_message = AsyncMock()
    context.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=50))
    return context


def tap(data):
    update, query = _tap(data)
    query.message.message_id = 10
    query.message.chat_id = 100
    query.message.reply_text = AsyncMock(return_value=SimpleNamespace(message_id=20))
    query.edit_message_reply_markup = AsyncMock()
    return update, query


def tap_card(data):
    update, query = tap(data)
    query.message.message_id = 20
    return update


def rate_reply(context, text, currency='IDR', trip=TRIP):
    update = _update(ALICE, text)
    update.message.message_id = 30
    update.message.chat_id = 100
    row = ROW if currency == 'IDR' else dict(ROW, rate=Decimal('.5'))
    update.message.reply_to_message = SimpleNamespace(
        from_user=SimpleNamespace(id=context.bot.id), message_id=25,
        text=bot._sgd_prompt(trip, currency, row, {1: 'Alice'}))
    return update


def test_screen_rates_lines_and_buttons(sgd, directory):
    text, markup = bot._sgd_screen(TRIP, directory)
    assert to_plain(text) == ('🧳 Island trip · all in SGD\n1 SGD = 100 IDR (ECB, 5 Jun)\n'
                    '1 USD = 2.0000 SGD (ECB, 5 Jun)\n\nTan family pays Carol SGD 11.60')
    assert _buttons(markup) == {'✏️ IDR rate': 'sgd:rate:7:IDR', '✏️ USD rate': 'sgd:rate:7:USD',
                                '✅ Tan family → Carol · SGD 11.60': 'sgd:new:7:1:1160',
                                '⬅ Back': 'bals:cur:7:IDR'}


def test_bill_with_no_payer_is_warned_not_called_settled(sgd, directory):
    """Codex review of #171: a payerless split bill must never read as "Everyone is settled"."""
    sgd[0][:] = [dict(transaction_id='x', date=DAY, currency='IDR', paid_by=None, splits={1: 20000, 3: 20000})]
    text, markup = bot._sgd_screen(TRIP, directory)
    assert '⚠️ 1 split entry has no payer recorded, so it is not counted.' in text
    assert 'Everyone is settled.' in text
    assert not [d for d in _buttons(markup).values() if d.startswith('sgd:new:')]


def test_missing_rates_have_no_confirm_and_failed_read_is_error(sgd, directory, monkeypatch):
    sgd[1].clear()
    text, markup = bot._sgd_screen(TRIP, directory)
    assert '⚠️ No IDR rate yet. Tap ✏️ IDR rate.' in text
    assert '⚠️ No USD rate yet. Tap ✏️ USD rate.' in text
    assert not any(key.startswith('✅') for key in _buttons(markup))
    assert len(_buttons(markup)) == 3
    monkeypatch.setattr(bot, 'get_trip_rates', lambda _: None)
    with pytest.raises(bot._SettlementUnavailable, match="Couldn't work out"):
        bot._sgd_screen(TRIP, directory)


def test_main_button_only_for_non_sgd_payments(sgd, directory):
    assert '💱 All in SGD' in _buttons(bot._bals_screen(TRIP, directory, DAY)[1])
    sgd[0][:] = sgd[0][:1]
    assert '💱 All in SGD' not in _buttons(bot._bals_screen(TRIP, directory, DAY)[1])
    sgd[0].clear()
    text, markup = bot._sgd_screen(TRIP, directory)
    assert 'Everyone is settled.' in text
    assert not any(key.startswith('✅') for key in _buttons(markup))


def test_truncation_only_enables_kept_lines(sgd, directory, monkeypatch):
    text, _ = bot._sgd_screen(TRIP, directory)
    monkeypatch.setattr(bot, 'TELEGRAM_MESSAGE_LIMIT', visible_len(text) - 5)
    text, markup = bot._sgd_screen(TRIP, directory)
    assert bot.BALS_CUT_SHORT in text
    assert not any(key.startswith('✅') for key in _buttons(markup))


async def test_open_only_looks_up_missing_rates(sgd, directory):
    context = context_for(directory)
    update, query = tap('bals:sgd:7')
    await bot.handle_bals_button(update, context)
    bot.reference_rate.assert_not_awaited()
    query.answer.assert_awaited_once_with()
    bot._refresh_saved_trip_sheet.assert_not_awaited()  # Nothing stored, nothing to refresh.
    del sgd[1]['IDR']
    bot.reference_rate.return_value = Decimal(101), DAY

    def store(trip_id, currency, rate, rated_on, source):
        sgd[1][currency] = dict(ROW, rate=rate, rate_date=rated_on)
        return True

    bot.upsert_trip_rate.side_effect = store
    update, query = tap('bals:sgd:7')
    await bot.handle_bals_button(update, context)
    bot.reference_rate.assert_awaited_once_with('SGD', 'IDR', DAY)
    assert '1 SGD = 101 IDR' in query.edit_message_text.await_args.args[0]
    assert query.edit_message_text.await_args.kwargs["parse_mode"] == "HTML"
    bot._refresh_saved_trip_sheet.assert_awaited_once_with(7)


async def test_open_failed_rate_read_does_not_lookup(sgd, directory):
    bot.get_trip_rates.side_effect = lambda _: None
    update, query = tap('bals:sgd:7')
    await bot.handle_bals_button(update, context_for(directory))
    query.answer.assert_awaited_once_with(bot.BALS_ERROR)
    bot.reference_rate.assert_not_awaited()


async def test_rate_prompt_uses_snapshot(sgd, directory):
    update, query = tap('sgd:rate:7:USD')
    await bot.handle_sgd_button(update, context_for(directory))
    assert 'Reply with how many SGD 1 USD cost' in query.message.reply_text.await_args.args[0]
    query.answer.assert_awaited_once_with()
    bot._load_directory.assert_not_called()


@pytest.mark.parametrize(('currency', 'value', 'expected'), [
    ('IDR', '110', Decimal(110)), ('USD', '2.5', Decimal('.4'))])
async def test_stateless_reply_upserts_canonical_rate_and_registers_report(sgd, directory, currency, value, expected):
    context = context_for(directory)
    context.user_data = {}  # No prompt or report state survives the restart.
    update = rate_reply(context, value, currency)
    await bot.handle_text(update, context)
    bot.upsert_trip_rate.assert_called_once_with(7, currency, expected, DAY, 'typed', 1)
    bot.extract_transactions.assert_not_awaited()
    assert context.user_data['bals_reports'][50] is directory
    assert context.bot.delete_message.await_args.kwargs['message_id'] == 30
    bot._refresh_saved_trip_sheet.assert_awaited_once_with(7)


async def test_bad_reply_replaces_prompt_and_deletes_reply_last(sgd, directory):
    context = context_for(directory)
    update = rate_reply(context, 'not a number')
    events = []
    update.message.reply_text.side_effect = lambda *a, **kw: events.append('prompt')
    context.bot.delete_message.side_effect = lambda **kw: events.append(kw['message_id'])
    await bot.handle_text(update, context)
    text = update.message.reply_text.await_args.args[0]
    assert to_plain(text).startswith(update.message.reply_to_message.text)
    assert '\n⚠️ ' in text
    assert events == ['prompt', 25, 30]
    bot.upsert_trip_rate.assert_not_called()
    bot.extract_transactions.assert_not_awaited()


async def test_reply_wrong_member_refused_and_not_extracted(sgd, directory):
    context = context_for(directory)
    update = rate_reply(context, '110')
    bot._load_bals_trip.return_value = None
    await bot.handle_text(update, context)
    update.message.reply_text.assert_awaited_once_with(bot.BALS_NOT_MEMBER)
    bot.upsert_trip_rate.assert_not_called()
    bot.extract_transactions.assert_not_awaited()


async def open_card(directory):
    context = context_for(directory)
    update, query = tap('sgd:new:7:1:1160')
    await bot.handle_sgd_button(update, context)
    query.answer.assert_awaited_once_with()
    card = context.user_data['pending_settlements'][20]
    return context, card


async def test_confirm_saves_each_part_with_own_fx_and_reverse_giver(sgd, directory):
    context, card = await open_card(directory)
    assert card['from_id'] == 1
    update, query = tap('sgd:confirm')
    query.message.message_id = 20
    await bot.handle_sgd_button(update, context)
    calls = [call.kwargs for call in bot.add_settlement.call_args_list]
    assert [(c['from_id'], c['to_id'], c['clears_amount'], c['paid_amount']) for c in calls] == [
        (1, 3, '200.00', '2.00'), (1, 3, '10.00', '10.00'), (3, 1, '0.20', '0.40')]
    assert calls[0]['fx_rate'] == Decimal(100)
    assert 'fx_rate' not in calls[1]
    assert calls[2]['fx_rate'] == Decimal('.5')
    assert all(c['paid_currency'] == 'SGD' and c['needs_statement_check'] is False for c in calls)
    assert all(' · all in SGD' in c['note'] for c in calls)
    assert all(c['for_id'] is None for c in calls)
    assert len({c['idempotency_key'] for c in calls}) == 3
    query.edit_message_reply_markup.assert_awaited_once()
    query.answer.assert_awaited_once_with()
    assert '✅ Paid back.' in query.edit_message_text.await_args.args[0]
    assert context.user_data['bals_reports'][50] is directory
    bot._refresh_saved_trip_sheet.assert_awaited_once_with(7)
    bot._load_directory.assert_not_called()
    # Resolved cards are toast-only, even for a late Who paid tap.
    update, query = tap('sgd:who')
    query.message.message_id = 20
    await bot.handle_sgd_button(update, context)
    query.edit_message_text.assert_not_awaited()
    query.answer.assert_awaited_once_with('✅ Paid back.')


async def test_second_part_failure_preserves_keys_and_retry(sgd, directory):
    context, card = await open_card(directory)
    keys = [p['idempotency_key'] for p in card['parts']]
    bot.add_settlement.side_effect = [True, RuntimeError('offline')]
    update, query = tap('sgd:confirm')
    query.message.message_id = 20
    await bot.handle_sgd_button(update, context)
    assert context.user_data['pending_settlements'][20]['parts'] == card['parts']
    assert [p['idempotency_key'] for p in card['parts']] == keys
    assert "Couldn't save. Try Confirm again." in query.edit_message_text.await_args.args[0]
    bot._refresh_saved_trip_sheet.assert_not_awaited()
    bot.add_settlement.side_effect = [False, True, True]
    await bot.handle_sgd_button(update, context)
    assert [c.kwargs['idempotency_key'] for c in bot.add_settlement.call_args_list] == keys[:2] + keys
    bot._refresh_saved_trip_sheet.assert_awaited_once_with(7)


@pytest.mark.parametrize('data', ['sgd:new:7:1:1161', 'sgd:new:7:0:1160', 'sgd:new:7:99:1160'])
async def test_stale_card_amount_or_index(sgd, directory, data):
    update, query = tap(data)
    await bot.handle_sgd_button(update, context_for(directory))
    query.answer.assert_awaited_once_with(bot.SETTLE_STALE)
    query.message.reply_text.assert_not_awaited()


async def test_no_report_snapshot_is_stale(sgd):
    update, query = tap('sgd:new:7:1:1160')
    await bot.handle_sgd_button(update, _context())
    query.answer.assert_awaited_once_with(bot.SETTLE_STALE)
    bot._load_bals_trip.assert_not_called()


async def test_zero_net_line_has_button_and_saves_gross_parts(sgd, directory):
    sgd[0][:] = [dict(currency='SGD', paid_by=3, splits={1: 100}),
                dict(currency='USD', paid_by=1, splits={3: 50})]
    text, markup = bot._sgd_screen(TRIP, directory)
    assert 'Tan family and Carol are even' in text
    assert 'sgd:new:7:1:0' in _buttons(markup).values()
    context = context_for(directory)
    update, query = tap('sgd:new:7:1:0')
    await bot.handle_sgd_button(update, context)
    card = context.user_data['pending_settlements'][20]
    bot._save_sgd_parts(card)
    assert [c.kwargs['paid_amount'] for c in bot.add_settlement.call_args_list] == ['1.00', '1.00']


async def test_payer_redraw_copy_and_on_behalf(sgd, directory):
    # Carol pays a Tan debt owed to Bob: she is outside the owing unit.
    sgd[0][:] = [dict(currency='IDR', paid_by=2, splits={1: 20000})]
    context = context_for(directory)
    update, query = tap('sgd:new:7:1:200')
    await bot.handle_sgd_button(update, context)
    original = context.user_data['pending_settlements'][20]
    update, query = tap('sgd:person:3')
    query.message.message_id = 20
    query.edit_message_text.side_effect = RuntimeError('Telegram unavailable')
    with pytest.raises(RuntimeError):
        await bot.handle_sgd_button(update, context)
    assert context.user_data['pending_settlements'][20] is original
    assert original['from_id'] == 1
    query.edit_message_text.side_effect = None
    await bot.handle_sgd_button(update, context)
    changed = context.user_data['pending_settlements'][20]
    assert changed['from_id'] == 3 and changed['for_id'] == 1
    bot._save_sgd_parts(changed)
    saved = bot.add_settlement.call_args.kwargs
    # #200: saved as Alice paying Bob, with Carol recorded as supplying the money.
    assert saved['from_id'] == 1 and saved['to_id'] == 2 and saved['for_id'] is None
    assert saved['supplied_payment_id'] == 90
    assert saved['note'].startswith('Carol (for Alice) · all in SGD')


async def test_partial_save_cannot_change_payer(sgd, directory):
    context, _ = await open_card(directory)
    bot.add_settlement.side_effect = [True, RuntimeError('offline')]
    update, query = tap('sgd:confirm')
    query.message.message_id = 20
    await bot.handle_sgd_button(update, context)
    update, query = tap('sgd:person:2')
    query.message.message_id = 20
    await bot.handle_sgd_button(update, context)
    query.answer.assert_awaited_once_with('Saving has started. Retry Confirm with the same payer.')
    assert context.user_data['pending_settlements'][20]['from_id'] == 1


async def test_partial_save_cannot_be_cancelled(sgd, directory):
    """Codex review of #171: Cancel after a half-saved Confirm would drop the retry keys."""
    context, card = await open_card(directory)
    bot.add_settlement.side_effect = [True, RuntimeError('offline')]
    update, query = tap('sgd:confirm')
    query.message.message_id = 20
    await bot.handle_sgd_button(update, context)
    # The redrawn card offers only Confirm.
    assert list(_buttons(query.edit_message_text.await_args.kwargs['reply_markup']).values()) == ['sgd:confirm']
    update, query = tap('sgd:cancel')
    query.message.message_id = 20
    await bot.handle_sgd_button(update, context)
    query.answer.assert_awaited_once_with('Some of this is already saved. Tap Confirm to finish it.')
    query.edit_message_text.assert_not_awaited()
    assert context.user_data['pending_settlements'][20]['parts'] == card['parts']


async def test_card_keeps_shortcut_rows_for_confirm(sgd, directory, monkeypatch):
    from app.services.balances import LinePart

    paths = (LinePart(1, 20000, ((('old', 1, 2, 20000),), (('new', 2, 3, 20000),))),)
    monkeypatch.setattr(bot, 'line_parts', lambda e, f, s, c, u, p, pool: paths if c == 'IDR' else None)
    _, card = await open_card(directory)
    bot._save_sgd_parts(card)
    assert bot.add_settlement.call_args_list[0].kwargs['bills'] == [
        dict(transaction_id='old', for_id=1, payer_id=2, cents=20000),
        dict(transaction_id='new', for_id=2, payer_id=3, cents=20000)]


async def test_normal_lines_save_their_bill_rows(sgd, directory):
    """#188: with the real line_parts, every part of a direct line saves its own bill rows,
    so no "All in SGD" payback is worked out again from the bills on a later read."""
    _, card = await open_card(directory)
    bot._save_sgd_parts(card)
    saved = {c.kwargs['clears_currency']: c.kwargs.get('bills') for c in bot.add_settlement.call_args_list}
    assert saved == {
        'SGD': [dict(transaction_id='a', for_id=1, payer_id=3, cents=1000)],
        'IDR': [dict(transaction_id='b', for_id=1, payer_id=3, cents=20000)],
        'USD': [dict(transaction_id='c', for_id=3, payer_id=1, cents=20)]}


async def test_lookup_failure_leaves_missing_rate(sgd, directory):
    del sgd[1]['IDR']
    update, query = tap('bals:sgd:7')
    await bot.handle_bals_button(update, context_for(directory))
    bot.upsert_trip_rate.assert_not_called()
    bot._refresh_saved_trip_sheet.assert_not_awaited()
    assert 'No IDR rate yet' in query.edit_message_text.await_args.args[0]
    assert not any(k.startswith('✅') for k in _buttons(query.edit_message_text.await_args.kwargs['reply_markup']))


async def test_rate_reply_storage_failure_is_error_not_success(sgd, directory):
    context = context_for(directory)
    update = rate_reply(context, '110')
    bot.upsert_trip_rate.return_value = False
    await bot.handle_text(update, context)
    update.message.reply_text.assert_awaited_once_with(bot.BALS_ERROR)
    context.bot.send_message.assert_not_awaited()
    bot._refresh_saved_trip_sheet.assert_not_awaited()
    bot.extract_transactions.assert_not_awaited()


async def test_shortcut_line_shows_tip_and_saves_each_debt_from_its_own_giver(sgd, directory):
    """#171: Carol's Lees owe Bob in IDR, Bob owes Alice in SGD, and the Lees already pay
    Alice. Each currency's screen keeps three lines; All in SGD moves Bob's 2.00 onto the
    Lees' line to Alice, and Confirm records it as two ordinary paybacks through Bob."""
    sgd[0][:] = [dict(transaction_id='a', date=DAY, currency='SGD', paid_by=1, splits={3: 1000}),
                 dict(transaction_id='b', date=DAY, currency='IDR', paid_by=2, splits={3: 20000}),
                 dict(transaction_id='c', date=DAY, currency='SGD', paid_by=1, splits={2: 500})]
    text, markup = bot._sgd_screen(TRIP, directory)
    assert to_plain(text).endswith('Lee family pays Alice SGD 12.00\nBob pays Alice SGD 3.00\n'
                         '💡 Lee family pays Alice the SGD 2.00 Bob owes, and pays Bob SGD 2.00 less.')
    assert 'sgd:new:7:1:1200' in _buttons(markup).values()
    context = context_for(directory)
    update, query = tap('sgd:new:7:1:1200')
    await bot.handle_sgd_button(update, context)
    card = context.user_data['pending_settlements'][20]
    card_text = query.message.reply_text.await_args.args[0]
    assert 'IDR 200.00 at 1 SGD = 100 IDR → SGD 2.00 that Lee family owes Bob' in card_text
    assert 'SGD 2.00 of what Bob owes Alice, passed on by Bob' in card_text
    # Bob is owed money on this card, but can still supply it (#200): only Alice, who receives
    # the line, is left out.
    assert [p.id for p in card['people']] == [3, 2]
    card = dict(card, from_id=3)
    bot._save_sgd_parts(card)
    calls = [c.kwargs for c in bot.add_settlement.call_args_list]
    assert [(c['from_id'], c['to_id'], c['for_id'], c['clears_currency'], c['clears_amount'],
             c['paid_amount']) for c in calls] == [
        (3, 1, None, 'SGD', '10.00', '10.00'),
        (3, 2, None, 'IDR', '200.00', '2.00'),
        (2, 1, None, 'SGD', '2.00', '2.00')]


async def test_moved_reverse_money_reads_as_part_of_what_is_passed_on(sgd, directory):
    """#171, seen on the test bot: Bob owes Alice IDR 400.00 (4.00) and Alice owes Bob USD 1.00
    (2.00), so Bob's line is 2.00 and moves whole onto the Lees' line to Alice. Alice's USD
    comes off what Bob passes on, not off the card, so the card's lines still add up to 12.00."""
    sgd[0][:] = [dict(transaction_id='a', date=DAY, currency='SGD', paid_by=1, splits={3: 1000}),
                 dict(transaction_id='b', date=DAY, currency='SGD', paid_by=2, splits={3: 500}),
                 dict(transaction_id='c', date=DAY, currency='IDR', paid_by=1, splits={2: 40000}),
                 dict(transaction_id='d', date=DAY, currency='USD', paid_by=2, splits={1: 100})]
    text, _ = bot._sgd_screen(TRIP, directory)
    assert to_plain(text).endswith('Lee family pays Alice SGD 12.00\nLee family pays Bob SGD 3.00\n'
                         '💡 Lee family pays Alice the SGD 2.00 Bob owes, and pays Bob SGD 2.00 less.')
    context = context_for(directory)
    update, query = tap('sgd:new:7:1:1200')
    await bot.handle_sgd_button(update, context)
    card_text = query.message.reply_text.await_args.args[0]
    assert card_text.splitlines()[1:5] == [
        'SGD 10.00',
        'SGD 2.00 that Lee family owes Bob',
        'IDR 400.00 at 1 SGD = 100 IDR → SGD 4.00 of what Bob owes Alice, passed on by Bob',
        'Less USD 1.00 at 1 USD = 2.0000 SGD → SGD 2.00 that Alice owes Bob, off what is passed on']
    card = dict(context.user_data['pending_settlements'][20], from_id=3)
    bot._save_sgd_parts(card)
    assert [(c.kwargs['from_id'], c.kwargs['to_id'], c.kwargs['clears_currency'],
             c.kwargs['paid_amount']) for c in bot.add_settlement.call_args_list] == [
        (3, 1, 'SGD', '10.00'), (3, 2, 'SGD', '2.00'), (2, 1, 'IDR', '4.00'), (1, 2, 'USD', '2.00')]


def save_as_rows(directory):
    """The saved paybacks in get_trip_settlements' shape, with supplied records joined on."""
    money = {n: c.kwargs for n, c in enumerate(bot.add_supplied_payment.call_args_list, start=90)}
    rows = []
    for call in bot.add_settlement.call_args_list:
        k = call.kwargs
        link = money.get(k.get('supplied_payment_id'))
        rows.append(dict(from_id=k['from_id'], to_id=k['to_id'], for_id=k['for_id'], date=k['date'],
                         cents=dollars_to_cents(k['clears_amount']), currency=k['clears_currency'],
                         paid_cents=dollars_to_cents(k['paid_amount']), paid_currency='SGD', note=k['note'],
                         fx_rate=k.get('fx_rate'), bills=list(k.get('bills', ())),
                         **(dict(supplied_payment_id=k['supplied_payment_id'], supplied_by_id=link['supplied_by_id'],
                                 supplied_for_id=link['for_id'], supplied_cents=link['cents'],
                                 supplied_currency=link['currency']) if link else {})))
    return rows


async def pay_line(directory, data, payer):
    """Open the line, pick who supplied the money, and Confirm."""
    context = context_for(directory)
    update, query = tap(data)
    await bot.handle_sgd_button(update, context)
    for action in (f'sgd:person:{payer}', 'sgd:confirm'):
        update, query = tap(action)
        query.message.message_id = 20
        await bot.handle_sgd_button(update, context)
    return context, query


async def test_netted_card_paid_by_an_outsider(sgd, directory):
    """#200: Carol owes Alice 10.00 and Alice owes Carol USD 2.00 (4.00), so the card asks 6.00.
    Bob hands Alice the 6.00. The paybacks are Carol's own, and Bob is owed 6.00, never 10.00."""
    sgd[0][:] = [dict(transaction_id='a', date=DAY, currency='SGD', paid_by=1, splits={3: 1000}),
                 dict(transaction_id='b', date=DAY, currency='USD', paid_by=3, splits={1: 200})]
    context = context_for(directory)
    update, query = tap('sgd:new:7:1:600')
    await bot.handle_sgd_button(update, context)
    assert [p.id for p in context.user_data['pending_settlements'][20]['people']] == [3, 2]
    update, query = tap('sgd:person:2')
    query.message.message_id = 20
    await bot.handle_sgd_button(update, context)
    assert query.edit_message_text.await_args.args[0].splitlines()[-2:] == [
        'Paid by: Bob, for Lee family',
        'Lee family owes Bob SGD 6.00, settled outside the bot.']
    update, query = tap('sgd:confirm')
    query.message.message_id = 20
    await bot.handle_sgd_button(update, context)
    money = bot.add_supplied_payment.call_args.kwargs
    assert (money['supplied_by_id'], money['for_id'], money['to_id'], money['cents'], money['currency'],
            money['trip_id']) == (2, 3, 1, 600, 'SGD', 7)
    rows = save_as_rows(directory)
    assert [(r['from_id'], r['to_id'], r['for_id'], r['cents'], r['currency'], r.get('supplied_payment_id'))
            for r in rows] == [(3, 1, None, 1000, 'SGD', 90), (1, 3, None, 200, 'USD', None)]
    assert rows[0]['note'] == 'Bob (for Lee family) · all in SGD'
    assert rows[1]['note'].startswith('Alice · all in SGD at ')
    # Every currency is settled, and the only help recorded is the net 6.00.
    families = dict(TRIP.families)
    assert trip_payments(sgd[0], families, rows) == []
    assert supplied_totals(families, rows, 'SGD') == ({(2, ('family', 'Lee')): 600}, {}, {(2, ('family', 'Lee')): [1]})
    assert all(behalf_totals(sgd[0], families, rows, c) == ({}, {}) for c in ('SGD', 'USD'))


async def test_middle_person_can_supply_a_shortened_line(sgd, directory):
    """#200, the Sydney case: the Lees owe Bob money too, and that is folded into their line to
    Alice. Bob supplies all of it: the whole line clears, nothing stays open to Bob, and the
    Lees owe Bob the full 12.00 outside the bot. Bob is never saved as paying Bob."""
    sgd[0][:] = [dict(transaction_id='a', date=DAY, currency='SGD', paid_by=1, splits={3: 1000, 2: 200}),
                 dict(transaction_id='b', date=DAY, currency='IDR', paid_by=2, splits={3: 20000})]
    await pay_line(directory, 'sgd:new:7:1:1200', 2)
    rows = save_as_rows(directory)
    assert [(r['from_id'], r['to_id'], r['currency'], r['cents'], r.get('supplied_payment_id')) for r in rows] == [
        (3, 1, 'SGD', 1000, 90), (3, 2, 'IDR', 20000, 90), (2, 1, 'SGD', 200, None)]
    families = dict(TRIP.families)
    assert trip_payments(sgd[0], families, rows) == []
    assert supplied_totals(families, rows, 'SGD')[0] == {(2, ('family', 'Lee')): 1200}


async def test_supplied_money_retry_reuses_its_key_and_only_offered_payers_count(sgd, directory):
    """A failed Confirm sends the same supplied record again; the receiver is never a payer."""
    sgd[0][:] = [dict(transaction_id='a', date=DAY, currency='SGD', paid_by=1, splits={3: 1000})]
    bot.add_settlement.side_effect = RuntimeError('offline')
    context, query = await pay_line(directory, 'sgd:new:7:1:1000', 2)
    assert "Couldn't save. Try Confirm again." in query.edit_message_text.await_args.args[0]
    # One transaction for the whole card: the failure committed nothing (Codex review, #200).
    conn = bot.get_connection.return_value.__enter__.return_value
    conn.commit.assert_not_called()
    bot.add_settlement.side_effect = None
    await bot.handle_sgd_button(tap_card('sgd:confirm'), context)
    first, second = [c.kwargs for c in bot.add_supplied_payment.call_args_list]
    assert first == second
    conn.commit.assert_called_once_with()
    assert all(c.kwargs['conn'] is conn for c in bot.add_settlement.call_args_list + bot.add_supplied_payment.call_args_list)
    bot.add_supplied_payment.reset_mock()
    context, query = await pay_line(directory, 'sgd:new:7:1:1000', 1)
    bot.add_supplied_payment.assert_not_called()


async def test_family_payer_and_even_line_supply_nothing(sgd, directory):
    """A member paying saves what it always did; an even line has no money to supply."""
    sgd[0][:] = [dict(transaction_id='a', date=DAY, currency='SGD', paid_by=1, splits={3: 1000})]
    await pay_line(directory, 'sgd:new:7:1:1000', 3)
    bot.add_supplied_payment.assert_not_called()
    assert 'supplied_payment_id' not in bot.add_settlement.call_args.kwargs
    sgd[0][:] = [dict(currency='SGD', paid_by=3, splits={1: 100}), dict(currency='USD', paid_by=1, splits={3: 50})]
    context = context_for(directory)
    update, _ = tap('sgd:new:7:1:0')
    await bot.handle_sgd_button(update, context)
    assert [p.id for p in context.user_data['pending_settlements'][20]['people']] == [1, 2]



def assert_no_share_claimed_twice(entries, card_parts):
    """Every payback's rows together never claim more of a share than is open on it (#202)."""
    opened = open_bill_shares(entries, dict(TRIP.families))
    claimed = {}
    for item in card_parts:
        for row in payment_rows(item['line_parts'], item['members'][0], item['part'].cents_in_currency):
            key = (row['transaction_id'], row['for_id'])
            claimed[key] = claimed.get(key, 0) + row['cents']
    assert {k: (v, opened[k]) for k, v in claimed.items() if v > opened[k]} == {}


# Carol owes Alice and Bob, and Bob owes Alice, so Carol's SGD line to Alice covers 20.00 of
# what Carol owes Bob: it ticks Bob's dinner. Her own line to Bob must then tick the taxi.
SHARED_BILLS = [
    dict(transaction_id='lunch', date=DAY, currency='SGD', paid_by=1, splits={3: 1000}),
    dict(transaction_id='dinner', date=DAY, currency='SGD', paid_by=2, splits={3: 2000}),
    dict(transaction_id='taxi', date=DAY, currency='SGD', paid_by=2, splits={3: 3000}),
    dict(transaction_id='hotel', date=DAY, currency='SGD', paid_by=1, splits={2: 2000})]


async def test_paybacks_on_one_card_never_tick_the_same_share(sgd, directory):
    """#202: Bob also owes Alice IDR, so Carol's line to Bob folds into her line to Alice and
    one Confirm saves both paybacks. Every bill ends up paid, none of them twice."""
    sgd[0][:] = SHARED_BILLS + [
        dict(transaction_id='villa', date=DAY, currency='IDR', paid_by=1, splits={2: 300000})]
    context = context_for(directory)
    update, _ = tap('sgd:new:7:1:6000')
    await bot.handle_sgd_button(update, context)
    card = context.user_data['pending_settlements'][20]
    assert_no_share_claimed_twice(sgd[0], card['parts'])
    bot._save_sgd_parts(dict(card, from_id=3))
    rows = save_as_rows(directory)
    assert trip_payments(sgd[0], dict(TRIP.families), rows) == []
    assert not any(open_bill_shares(sgd[0], dict(TRIP.families), rows).values())


async def test_two_cards_on_one_screen_never_tick_the_same_share(sgd, directory):
    """#202: the same bills with no IDR stay two lines, so two cards. Opened from one report,
    they tick different shares whichever is confirmed first."""
    sgd[0][:] = SHARED_BILLS
    parts = []
    for data in ('sgd:new:7:1:3000', 'sgd:new:7:2:3000'):
        context = context_for(directory)
        update, _ = tap(data)
        await bot.handle_sgd_button(update, context)
        parts.extend(context.user_data['pending_settlements'][20]['parts'])
    assert_no_share_claimed_twice(sgd[0], parts)
