"""Pending date edits use fake Telegram objects, never a database or model."""

from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import ForceReply

import app.bot_core as bot_core
from test_bot_core import _context, _tap
from test_paid_by_button import _card, _data, _labels
from test_splits_card import _confirm


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Fix the SGT calendar independently of the machine running the tests."""
    monkeypatch.setattr(bot_core, 'get_sgt_now', lambda: datetime(2026, 12, 1))


async def _press(context, data):
    """Every tap must answer once, after all edits and prompt work."""
    update, query = _tap(data)
    await bot_core.handle_date_button(update, context)
    query.answer.assert_awaited_once()
    assert query.mock_calls[-1][0] == 'answer'
    return query


def _bot(context):
    """Install only asynchronous Telegram stubs."""
    context.bot = SimpleNamespace(id=99, send_message=AsyncMock(
        return_value=SimpleNamespace(message_id=600)),
        edit_message_text=AsyncMock(), delete_message=AsyncMock())


def _reply(text='28 Nov', prompt_id=600):
    """A bot-owned prompt is recognisable even without its in-memory link."""
    return SimpleNamespace(message=SimpleNamespace(text=text, chat_id=123, message_id=601,
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=602)),
        reply_to_message=SimpleNamespace(message_id=prompt_id, from_user=SimpleNamespace(id=99),
                                        text=bot_core._date_prompt())))


@pytest.mark.parametrize('fields', [{}, {'closed_account': True},
                                  {'suspected_duplicate': {'id': 1}}, {'category': 'YouTrip top-up'}])
def test_button_on_every_card(fields):
    markup = bot_core._keyboard_for(fields)
    assert _data(markup)[-1] == ['date:menu']
    assert _labels(markup)[-1] == ['📅 Change date']


async def test_menu_back_and_pick(monkeypatch, directory):
    context, pending = await _card(monkeypatch, directory)
    pending.update(date='2026-12-01', date_warning='old warning', trip_id=7,
                   trip_offer={'id': 7, 'name': 'Beach Trip'},
                   date_reference={'kind': 'today'})
    before = deepcopy(pending)
    loader = MagicMock(side_effect=AssertionError('Directory loaded on tap'))
    monkeypatch.setattr(bot_core, '_load_directory', loader)
    query = await _press(context, 'date:menu')
    markup = query.edit_message_reply_markup.await_args.kwargs['reply_markup']
    assert _labels(markup) == [['✓ Today 1 Dec', 'Yesterday 30 Nov'],
                             ['Sun 29 Nov', 'Sat 28 Nov', 'Fri 27 Nov'],
                             ['✏️ Type a date', '⬅ Back']]
    assert _data(markup)[0] == ['date:set:2026-12-01', 'date:set:2026-11-30']
    query = await _press(context, 'date:back')
    assert query.edit_message_reply_markup.await_args.kwargs['reply_markup'] == bot_core._keyboard_for(pending)
    assert pending == before
    query = await _press(context, 'date:set:2026-11-29')
    assert pending == dict(before, date='2026-11-29', date_warning=None)
    assert query.answer.await_args.args == ('📅 29 Nov',)
    assert query.edit_message_text.await_args.kwargs['parse_mode'] == 'HTML'
    loader.assert_not_called()


async def test_same_date_closes_menu_and_clears_a_stale_warning(monkeypatch, directory):
    """Picking the date already shown is a deliberate answer: the menu closes, and an old
    "couldn't work out the date" warning goes, since the user has now said which day."""
    context, pending = await _card(monkeypatch, directory)
    pending.update(date='2026-11-29', date_warning="Couldn't work out the date, so today was used.")
    before = deepcopy(pending)
    query = await _press(context, 'date:set:2026-11-29')
    assert pending == dict(before, date_warning=None)
    assert query.edit_message_text.await_args.kwargs['reply_markup'] == bot_core._keyboard_for(pending)


async def test_tapped_date_closes_an_open_type_prompt(monkeypatch, directory):
    context, pending = await _card(monkeypatch, directory)
    _bot(context)
    await _press(context, 'date:type')
    assert context.user_data['date_prompt_of_card']
    await _press(context, 'date:set:2026-11-30')
    assert not context.user_data['date_prompt_of_card'] and not context.user_data['date_prompts']
    assert context.bot.delete_message.await_args.kwargs["message_id"] == 600


@pytest.mark.parametrize('value', ['2026-11-23', '2026-12-02', '2026-02-30',
                                   '20261129', '2026-1-1', 'nonsense'])
async def test_stale_date_refused(monkeypatch, directory, value):
    context, pending = await _card(monkeypatch, directory)
    before = deepcopy(pending)
    query = await _press(context, 'date:set:' + value)
    assert query.answer.await_args.args == ('⚠️ This button is no longer supported. Please send the entry again.',)
    query.edit_message_text.assert_not_awaited()
    assert pending == before


async def test_seven_days_back_accepted(monkeypatch, directory):
    context, pending = await _card(monkeypatch, directory)
    await _press(context, 'date:set:2026-11-24')
    assert pending['date'] == '2026-11-24'


@pytest.mark.parametrize('state', ['saved', 'cancelled', 'missing'])
@pytest.mark.parametrize('data', ['date:menu', 'date:back', 'date:type', 'date:set:2026-11-29'])
async def test_resolved_toast_only(state, data):
    context = _context()
    _bot(context)
    if state != 'missing':
        bot_core._mark_card_resolved(context, 500, state)
    query = await _press(context, data)
    query.edit_message_text.assert_not_awaited()
    query.edit_message_reply_markup.assert_not_awaited()
    context.bot.send_message.assert_not_awaited()


@pytest.mark.parametrize('replace', [False, True])
async def test_failed_or_replaced_redraw_keeps_pending(monkeypatch, directory, replace):
    context, pending = await _card(monkeypatch, directory)
    before = deepcopy(pending)
    update, query = _tap('date:set:2026-11-29')

    async def redraw(*args, **kwargs):
        if replace:
            context.user_data['pending_cards'][500] = dict(before)
        else:
            raise RuntimeError('offline')

    query.edit_message_text.side_effect = redraw
    await bot_core.handle_date_button(update, context)
    assert pending == before
    query.answer.assert_awaited_once()
    assert query.mock_calls[-1][0] == 'answer'


async def test_type_replaces_own_prompt_only(monkeypatch, directory):
    context, pending = await _card(monkeypatch, directory)
    _bot(context)
    context.user_data.update(split_prompts={700: 500}, split_prompt_of_card={500: 700})
    before = deepcopy(pending)
    await _press(context, 'date:type')
    sent = context.bot.send_message.await_args.kwargs
    assert sent['text'] == bot_core.DATE_PROMPT_LINE + '\ne.g. 28 Nov, 28/11 or 2026-11-28'
    assert isinstance(sent['reply_markup'], ForceReply)
    assert sent['reply_markup'].input_field_placeholder == '28 Nov'
    context.bot.send_message.return_value.message_id = 603
    await _press(context, 'date:type')
    assert context.user_data['date_prompts'] == {603: 500}
    assert context.user_data['date_prompt_of_card'] == {500: 603}
    assert context.user_data['split_prompts'] == {700: 500}
    assert context.user_data['split_prompt_of_card'] == {500: 700}
    assert context.bot.delete_message.await_args.kwargs['message_id'] == 600
    assert pending == before


@pytest.mark.parametrize('text,iso,warning', [('28 Nov', '2026-11-28', None),
    ('2027-01-01', '2027-01-01', 'This date is in the future.'),
    ('2020-01-01', '2020-01-01', 'This date is more than 60 days ago.')])
async def test_good_reply(monkeypatch, directory, text, iso, warning):
    context, pending = await _card(monkeypatch, directory)
    _bot(context)
    await _press(context, 'date:type')
    before = deepcopy(pending)
    update = _reply(text)
    assert await bot_core._date_reply(update, context)
    assert pending == dict(before, date=iso, date_warning=warning)
    assert not context.user_data['date_prompts']
    assert not context.user_data['date_prompt_of_card']
    assert [call.kwargs['message_id'] for call in context.bot.delete_message.await_args_list] == [600, 601]
    update.message.reply_text.assert_not_awaited()


@pytest.mark.parametrize('failure', ['parse', 'redraw'])
async def test_bad_reply_replacement(monkeypatch, directory, failure):
    context, pending = await _card(monkeypatch, directory)
    _bot(context)
    await _press(context, 'date:type')
    before = deepcopy(pending)
    if failure == 'redraw':
        context.bot.edit_message_text.side_effect = RuntimeError('offline')
    update = _reply('garbage' if failure == 'parse' else '28 Nov')
    assert await bot_core._date_reply(update, context)
    assert pending == before
    text = update.message.reply_text.await_args.args[0]
    assert text.startswith(bot_core._date_prompt() + '\n⚠️ ')
    expected = "Couldn't read a date" if failure == 'parse' else "Couldn't change the date"
    assert expected in text
    assert context.user_data['date_prompts'] == {602: 500}
    assert context.user_data['date_prompt_of_card'] == {500: 602}
    assert [call.kwargs['message_id'] for call in context.bot.delete_message.await_args_list] == [600, 601]


async def test_expired_reply_never_extracted(monkeypatch, directory):
    context = _context()
    _bot(context)
    monkeypatch.setattr(bot_core, 'authorize', AsyncMock(return_value=directory))
    extraction = AsyncMock(side_effect=AssertionError('Date reply extracted'))
    monkeypatch.setattr(bot_core, 'process_expense_text', extraction)
    update = _reply()
    await bot_core.handle_text(update, context)
    assert 'expired' in update.message.reply_text.await_args.args[0]
    assert context.bot.delete_message.await_count == 2
    extraction.assert_not_awaited()


@pytest.mark.parametrize('state', ['saved', 'cancelled', 'missing'])
async def test_reply_to_resolved_card_clears_prompt(state):
    context = _context()
    _bot(context)
    context.user_data.update(date_prompts={600: 500}, date_prompt_of_card={500: 600})
    if state != 'missing':
        bot_core._mark_card_resolved(context, 500, state)
    update = _reply()
    assert await bot_core._date_reply(update, context)
    assert "can't be changed" in update.message.reply_text.await_args.args[0]
    assert not context.user_data['date_prompts']
    context.bot.edit_message_text.assert_not_awaited()


@pytest.mark.parametrize('cancel', [False, True])
async def test_confirm_and_cancel_clear_prompt(monkeypatch, directory, cancel):
    context, pending = await _card(monkeypatch, directory)
    _bot(context)
    await _press(context, 'date:set:2026-11-29')
    await _press(context, 'date:type')
    if cancel:
        update, _ = _tap('cancel_save')
        await bot_core.handle_button_click(update, context)
    else:
        save, _ = await _confirm(monkeypatch, context)
        assert save.call_args.kwargs['date_str'] == '2026-11-29'
    assert not context.user_data['date_prompts']
    assert not context.user_data['date_prompt_of_card']
    assert context.bot.delete_message.await_args.kwargs['message_id'] == 600


def test_handler_before_catchall(monkeypatch):
    monkeypatch.setattr(bot_core, 'TOKEN', '123:test-token-not-real')
    handlers = bot_core.get_application().handlers[0]
    first = next(h for h in handlers if getattr(h, 'pattern', None) is not None
                 and h.pattern.match('date:menu') or h.callback is bot_core.handle_button_click)
    assert first.callback is bot_core.handle_date_button
