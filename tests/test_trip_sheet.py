"""Fictional bill layouts and stubbed Sheets traffic; no Google or database access."""
import asyncio
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.add_expense import format_cents
from app.services import trip_sheet as sheet
from app.services.trips import trip_sheet_target

NOW = datetime(2026, 11, 22, 21, 5, tzinfo=timezone(timedelta(hours=8)))
NAMES = {1: "Alice", 2: "Bob", 3: "Carol"}
SHEET_ID = "fictional_sheet_id_1234567890"


def bill(key="one", **changes):
    """Use precisely the split-entry query's shape."""
    result = dict(transaction_id=key, date="2026-11-22", description="dinner\n  with friends",
                  amount=300000, currency="SGD", paid_by=1, splits={1: 100000, 2: 100000, 3: 100000})
    return {**result, **changes}


def payback(cents, **changes):
    """An old rowless payback defaults to Bob paying Alice."""
    return {**dict(from_id=2, to_id=1, cents=cents, currency="SGD"), **changes}


def test_layout_paid_partial_unpaid_and_currencies():
    """Gross shares omit the payer and preserve order, cents and currency boundaries."""
    entries = [bill(), bill("two", currency="AUD", date=date(2026, 11, 23), description="=1+1")]
    rows = sheet.sheet_rows("Beach", entries, [payback(100000), payback(12345, for_id=3)], {}, NAMES, NOW)
    assert all(len(row) == 10 for row in rows)
    assert rows[0][0] == "Beach: every trip entry, one row each, before netting"
    assert rows[3][4] == "Owed to / paid by"
    assert rows[1][0] == ("Updated 22 Nov 2026 21:05 SGT. /trip_bals nets these into fewer payments, "
                          "so its lines differ.")
    assert rows[4] == ["2026-11-22", "dinner with friends", "SGD", 3000.0, "Alice",
                       "Bob 1,000.00 ✅\nCarol 1,000.00 (876.55 left)",
                       2000.0, 1123.45, 876.55, "⏳ Carol"]
    assert rows[5] == ["2026-11-23", "=1+1", "AUD", 3000.0, "Alice",
                       "Bob 1,000.00\nCarol 1,000.00", 2000.0, 0.0, 2000.0, "⏳ Bob, Carol"]
    assert rows[4][8] == float(format_cents(87655))


def test_old_payback_clears_oldest_first():
    """Rowless payments use open_bill_shares' allocation, never display-side netting."""
    rows = sheet.sheet_rows("Beach", [bill("old", splits={2: 100}), bill("new", splits={2: 200})],
                            [payback(150)], {}, NAMES, NOW)
    assert rows[4][5:] == ["Bob 1.00 ✅", 1.0, 1.0, 0.0, "✅ Paid"]
    assert rows[5][5:] == ["Bob 2.00 (1.50 left)", 2.0, 0.5, 1.5, "⏳ Bob"]


def test_no_payer_and_empty_trip():
    """Unknown payers are visibly excluded; an empty trip still has headers."""
    description = "raw words " * 400
    rows = sheet.sheet_rows("Beach", [bill(paid_by=None, description=description)], [], {}, NAMES, NOW)
    assert rows[4][1] == description.strip()
    assert rows[4][4:] == ["⚠️ no payer recorded", "Alice 1,000.00\nBob 1,000.00\nCarol 1,000.00",
                          "", "", "", "⚠️ Not counted in balances"]
    rows = sheet.sheet_rows("Beach", [], [], {}, NAMES, NOW)
    assert rows[3][0] == "Date"
    assert rows[4] == ["No entries on this trip yet."] + [""] * 9
    assert all(len(row) == 10 for row in rows)


@pytest.fixture
def writing(monkeypatch):
    """Replace every read and token request before a writer can reach external I/O."""
    conn = MagicMock()
    conn.execute.return_value.all.return_value = list(NAMES.items())
    monkeypatch.setattr(sheet, "get_read_connection", lambda: nullcontext(conn))
    monkeypatch.setattr(sheet, "trip_sheet_target", MagicMock(return_value=("Beach", SHEET_ID)))
    monkeypatch.setattr(sheet, "trip_families", lambda *_: ())
    monkeypatch.setattr(sheet, "get_trip_split_entries", MagicMock(return_value=[bill(description="=1+1")]))
    monkeypatch.setattr(sheet, "get_trip_settlements", MagicMock(return_value=[]))
    monkeypatch.setattr(sheet, "get_trip_unsplit_entries", MagicMock(return_value=[]))
    monkeypatch.setattr(sheet, "get_trip_rates", MagicMock(return_value={}))
    monkeypatch.setattr(sheet, "get_sgt_now", lambda: NOW)
    monkeypatch.setattr(sheet, "_access_token", AsyncMock(return_value="fictional-token"))
    monkeypatch.setattr(sheet, "_trip_locks", {})
    monkeypatch.setattr(sheet, "_off_printed", False)
    return conn


def transport(monkeypatch, handler):
    """Use real httpx request construction with an entirely in-memory transport."""
    client = httpx.AsyncClient
    factory = MagicMock(side_effect=lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(sheet.httpx, "AsyncClient", factory)
    return factory


async def test_no_target_skips_token_and_http(writing, monkeypatch):
    """Unconfigured trips make no identity or network request."""
    sheet.trip_sheet_target.return_value = None
    client = transport(monkeypatch, lambda _: pytest.fail("unexpected HTTP"))
    await sheet.refresh_trip_sheet(7)
    sheet._access_token.assert_not_awaited()
    client.assert_not_called()
    writing.execute.assert_not_called()


@pytest.mark.parametrize("query", ["get_trip_split_entries", "get_trip_settlements", "get_trip_unsplit_entries"])
@pytest.mark.parametrize("raises", [False, True])
async def test_failed_read_never_writes(writing, monkeypatch, capsys, query, raises):
    """None and raised read failures must never publish an apparently settled trip."""
    monkeypatch.setattr(sheet, query, MagicMock(return_value=None, side_effect=RuntimeError("read failed") if raises else None))
    client = transport(monkeypatch, lambda _: pytest.fail("unexpected HTTP"))
    await sheet.refresh_trip_sheet(7)
    assert "Trip sheet not updated for trip 7:" in capsys.readouterr().out
    client.assert_not_called()


async def test_write_then_clear_raw_ranges(writing, monkeypatch):
    """The new contents land before stale rows are cleared, using RAW for formula text."""
    import json
    requests = []
    book = {"sheets": [{"properties": {"sheetId": 0, "title": "Bills"}},
                       {"properties": {"sheetId": 42, "title": "Settle in SGD"}}]}
    transport(monkeypatch, lambda request: requests.append(request) or httpx.Response(
        200, json=book if request.method == "GET" else {}))
    await sheet.refresh_trip_sheet(7)
    assert [r.method for r in requests] == ["PUT", "POST", "PUT", "POST", "PUT", "POST", "POST", "GET", "POST",
                                            "PUT", "POST"]
    assert requests[0].url.path == f"/v4/spreadsheets/{SHEET_ID}/values/A1:J5"
    assert dict(requests[0].url.params) == {"valueInputOption": "RAW"}
    assert requests[1].url.path.endswith("/values/A6:J:clear")
    assert json.loads(requests[0].content)["values"][4][1] == "=1+1"
    summary = sheet.summary_rows("Beach", sheet.get_trip_split_entries.return_value, [], {}, NAMES, NOW)
    assert requests[2].url.path.endswith(f"/values/'Summary'!A1:E{len(summary)}")
    assert dict(requests[2].url.params) == {"valueInputOption": "RAW"}
    assert json.loads(requests[2].content)["values"] == summary
    assert requests[3].url.path.endswith(f"/values/'Summary'!A{len(summary) + 1}:E:clear")
    settle = sheet.settle_rows("Beach", sheet.get_trip_split_entries.return_value, [], {}, NAMES, {}, NOW)
    assert requests[4].url.path.endswith(f"/values/'Settle in SGD'!A1:H{len(settle)}")
    assert dict(requests[4].url.params) == {"valueInputOption": "RAW"}
    assert json.loads(requests[4].content)["values"] == settle
    assert requests[5].url.path.endswith(f"/values/'Settle in SGD'!A{len(settle) + 1}:Z:clear")
    assert requests[6].url.path.endswith(f"/values/'Settle in SGD'!I1:Z{len(settle)}:clear")
    # Formatting comes last, aimed at the Settle tab's own id, after its figures are written.
    assert requests[7].url.path == f"/v4/spreadsheets/{SHEET_ID}"
    assert requests[8].url.path == f"/v4/spreadsheets/{SHEET_ID}:batchUpdate"
    formats = json.loads(requests[8].content)["requests"]
    assert formats[0] == {"repeatCell": {"range": {"sheetId": 42}, "cell": {"userEnteredFormat": {}},
                                         "fields": "userEnteredFormat"}}
    assert {r["repeatCell"]["range"]["sheetId"] for r in formats if "repeatCell" in r} == {42}
    # The Paybacks tab is written last, in its own try.
    paybacks = sheet.payback_rows("Beach", sheet.get_trip_split_entries.return_value, [], {}, NAMES, NOW)
    assert requests[9].url.path.endswith(f"/values/'Paybacks'!A1:K{len(paybacks)}")
    assert dict(requests[9].url.params) == {"valueInputOption": "RAW"}
    assert json.loads(requests[9].content)["values"] == paybacks
    assert requests[10].url.path.endswith(f"/values/'Paybacks'!A{len(paybacks) + 1}:K:clear")
    sheet.get_trip_rates.assert_called_once_with(7)
    sheet.get_trip_split_entries.assert_called_once_with(7)
    sheet.get_trip_settlements.assert_called_once_with(7)
    assert requests[0].headers["Authorization"] == "Bearer fictional-token"


@pytest.mark.parametrize("failed_method", ["PUT", "POST"])
async def test_http_error_is_bounded_and_never_raised(writing, monkeypatch, capsys, failed_method):
    """A failed PUT never clears, and either failure only prints a short diagnostic."""
    requests = []
    def respond(request):
        """Fail the selected stage of the write."""
        requests.append(request)
        return httpx.Response(403 if request.method == failed_method else 200, text="x" * 500)
    transport(monkeypatch, respond)
    await sheet.refresh_trip_sheet(7)
    output = capsys.readouterr().out
    assert output == "Trip sheet not updated for trip 7: HTTP 403: " + "x" * 300 + "\n"
    assert len(requests) == (1 if failed_method == "PUT" else 2)


@pytest.fixture
def identity(monkeypatch):
    """Clear the module's cache and both identity selectors for each token test."""
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("SHEETS_IMPERSONATE_SA", raising=False)
    monkeypatch.setattr(sheet, "_token", None)
    monkeypatch.setattr(sheet, "_token_until", 0)


async def test_metadata_token_cached_and_expires(identity, monkeypatch):
    """Cloud Run's scoped token is reused only until its refresh margin."""
    monkeypatch.setenv("K_SERVICE", "fictional-service")
    clock = MagicMock(return_value=100)
    monkeypatch.setattr(sheet.time, "monotonic", clock)
    requests = []
    transport(monkeypatch, lambda request: requests.append(request) or
              httpx.Response(200, json={"access_token": "fictional-token", "expires_in": 3600}))
    assert await sheet._access_token() == "fictional-token"
    assert await sheet._access_token() == "fictional-token"
    assert len(requests) == 1
    assert str(requests[0].url).startswith(sheet._METADATA)
    assert requests[0].headers["Metadata-Flavor"] == "Google"
    assert requests[0].url.params["scopes"] == sheet._SCOPE
    clock.return_value = 3640
    await sheet._access_token()
    assert len(requests) == 2


async def test_local_impersonation_cached(identity, monkeypatch):
    """Local identity requires explicit impersonation and uses the final stdout line."""
    monkeypatch.setenv("SHEETS_IMPERSONATE_SA", "fictional@example.invalid")
    monkeypatch.setattr(sheet.shutil, "which", lambda _: "gcloud")
    run = MagicMock(return_value=MagicMock(returncode=0, stdout="notice\nfictional-token\n"))
    monkeypatch.setattr(sheet.subprocess, "run", run)
    assert await sheet._access_token() == await sheet._access_token() == "fictional-token"
    run.assert_called_once_with(["gcloud", "auth", "print-access-token",
                                 "--impersonate-service-account=fictional@example.invalid",
                                 f"--scopes={sheet._SCOPE}"], capture_output=True, text=True)


async def test_no_identity_prints_once(writing, monkeypatch, capsys):
    """An off writer explains itself once per process, regardless of trip count."""
    sheet._access_token.return_value = None
    client = transport(monkeypatch, lambda _: pytest.fail("unexpected HTTP"))
    await sheet.refresh_trip_sheet(7)
    await sheet.refresh_trip_sheet(8)
    assert capsys.readouterr().out == (
        "Trip sheet writes are off here (no Cloud Run identity, no SHEETS_IMPERSONATE_SA).\n")
    client.assert_not_called()


async def test_no_identity_returns_none(identity):
    """Without an explicit identity the token helper cannot invoke any provider."""
    assert await sheet._access_token() is None


async def test_trip_lock_covers_reads_through_clear(writing, monkeypatch):
    """A second refresh waits to read until the first has finished both tabs."""
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def respond(request):
        """Hold the first PUT so the second refresh has time to queue."""
        calls.append(request.method)
        if len(calls) == 1:
            started.set()
            await release.wait()
        return httpx.Response(200)
    transport(monkeypatch, respond)
    first = asyncio.create_task(sheet.refresh_trip_sheet(7))
    await started.wait()
    second = asyncio.create_task(sheet.refresh_trip_sheet(7))
    await asyncio.sleep(0)
    assert sheet.get_trip_split_entries.call_count == 1
    release.set()
    await asyncio.gather(first, second)
    assert calls == ["PUT", "POST", "PUT", "POST", "PUT", "POST", "POST", "GET", "PUT", "POST"] * 2
    assert sheet.get_trip_split_entries.call_count == 2


@pytest.mark.parametrize("row, expected", [(None, None), (("Beach", SHEET_ID), ("Beach", SHEET_ID))])
def test_target_query(row, expected):
    """Only configured destinations come back, with a bound trip id."""
    conn = MagicMock()
    conn.execute.return_value.first.return_value = row
    assert trip_sheet_target(conn, 7) == expected
    assert "sheet_id IS NOT NULL" in str(conn.execute.call_args.args[0])
    assert conn.execute.call_args.args[1] == {"trip_id": 7}


@pytest.mark.parametrize("stage", ["PUT", "POST"])
async def test_summary_failure_preserves_bill_write(writing, monkeypatch, capsys, stage):
    """A missing Summary tab or failed clear prints once after the bill write."""
    requests = []
    def respond(request):
        requests.append(request)
        failed = "'Summary'!" in request.url.path and request.method == stage
        return httpx.Response(400 if failed else 200, text="missing\nSummary")
    transport(monkeypatch, respond)
    await sheet.refresh_trip_sheet(7)
    assert len(requests) == (3 if stage == "PUT" else 4)
    assert requests[1].url.path.endswith('/A6:J:clear')
    assert capsys.readouterr().out == "Trip sheet not updated for trip 7: HTTP 400: missing Summary\n"


def test_summary_two_currencies_help_and_counts():
    """Counts use the payment engine; relatives and outside families stay separate."""
    entries = [bill(splits={2: 100, 3: 200, 4: 300}),
               bill('aud', currency='AUD', splits={2: 400})]
    settlements = [payback(150, for_id=3), payback(200, for_id=4)]
    families = {2: 'Blue', 3: 'Blue', 4: 'Red'}
    rows = sheet.summary_rows('Beach', entries, settlements, families, NAMES, NOW)
    assert all(len(r) == 5 for r in rows)
    assert rows[0][0] == 'Beach ' + chr(183) + ' summary'
    assert rows[1][0] == ('Updated 22 Nov 2026 21:05 SGT. Totals match /trip_bals; '
                           'the first tab lists bills before netting.')
    assert rows[3][0] == 'AUD'
    payments = sheet.trip_payments(entries, families, settlements)
    for currency in ['AUD', 'SGD']:
        i = next(i for i, row in enumerate(rows) if row[0] == currency)
        done = [s['cents'] for s in settlements if s['currency'] == currency]
        left = [p.cents for cur, p in payments if cur == currency]
        assert rows[i+1] == ['Paybacks done', len(done), sheet._number(sum(done)), '', '']
        assert rows[i+2] == ['Still to settle', len(left), sheet._number(sum(left)), '', '']
    assert ['Bob', 'Red family', 2.0, '', ''] in rows
    assert ['Bob', 'Carol', 1.5, '', ''] in rows
    assert rows.count(['Paid by', 'Paid for', 'Amount', '', '']) == 2
    assert rows[7:10] == [['Paid on behalf of another family', '', '', '', ''],
                          ['None yet.', '', '', '', ''], ['', '', '', '', '']]


def test_summary_empty_and_unknown_names():
    rows = sheet.summary_rows('Beach', [], [], {}, {}, NOW)
    assert rows[3] == ['No split bills on this trip yet.', '', '', '', '']
    rows = sheet.summary_rows('Beach', [bill(splits={9: 100})],
                              [payback(100, for_id=9)], {}, {}, NOW)
    assert ['Person 2', 'Person 9', 1.0, '', ''] in rows


def test_opposite_shares_after_part_payback_are_cleared_only_on_bill_tab():
    entries = [bill('big', splits={2: 22649}), bill('small', paid_by=2, splits={1: 16412})]
    settlements = [payback(6237)]
    opened = sheet.open_bill_shares(entries, {}, settlements)
    assert opened == {('big', 2): 16412, ('small', 1): 16412}
    summary = sheet.summary_rows('Beach', entries, settlements, {}, NAMES, NOW)
    rows = sheet.sheet_rows('Beach', entries, settlements, {}, NAMES, NOW)
    assert rows[4][5:] == ['Bob 226.49 ✅ (offset)', 226.49, 226.49, 0.0, '✅ Paid']
    assert rows[5][5:] == ['Alice 164.12 ✅ (offset)', 164.12, 164.12, 0.0, '✅ Paid']
    assert sheet.summary_rows('Beach', entries, settlements, {}, NAMES, NOW) == summary
    assert ['Paybacks done', 1, 62.37, '', ''] in summary
    assert sheet.open_bill_shares(entries, {}, settlements) == opened


def test_offset_helper_preserves_input_and_allocates_in_received_order():
    """Same-date ties follow received order, not transaction ids."""
    entries = [bill('z', splits={2: 100}), bill('a', splits={2: 200}),
               bill('reverse', paid_by=2, splits={1: 150})]
    opened = {('z', 2): 100, ('a', 2): 200, ('reverse', 1): 150}
    reduced, offsets = sheet.offset_open_shares(entries, opened)
    assert reduced == {('z', 2): 0, ('a', 2): 150, ('reverse', 1): 0}
    assert offsets == {('z', 2): 100, ('a', 2): 50, ('reverse', 1): 150}
    assert opened == {('z', 2): 100, ('a', 2): 200, ('reverse', 1): 150}
    rows = sheet.sheet_rows('Beach', entries, [], {}, NAMES, NOW)
    assert rows[5][5:] == ['Bob 2.00 (1.50 left)', 2.0, 0.5, 1.5, '⏳ Bob']


def test_offsets_stay_within_pair_currency_and_known_payer():
    entries = [bill('one', splits={2: 100, 3: 200}),
               bill('two', paid_by=2, splits={1: 100}),
               bill('aud', paid_by=3, currency='AUD', splits={1: 200}),
               bill('unknown', paid_by=None, splits={1: 300})]
    opened = {('one', 2): 100, ('one', 3): 200, ('two', 1): 100,
              ('aud', 1): 200, ('unknown', 1): 300}
    reduced, offsets = sheet.offset_open_shares(entries, opened)
    assert reduced == {**opened, ('one', 2): 0, ('two', 1): 0}
    assert offsets == {('one', 2): 100, ('two', 1): 100}


# The Settle in SGD tab. Fictional families: Blue (Alice, Bob), Red (Carol), Green (Dave).
FAMILIES = {1: 'Blue', 2: 'Blue', 3: 'Red', 4: 'Green'}
NAMES4 = {**NAMES, 4: 'Dave'}
RATES = {'AUD': '1.175', 'MYR': '3.189'}


def _table(rows, title):
    """The rows under a title, up to the next blank row."""
    start = next(i for i, r in enumerate(rows) if r[0] == title) + 1
    end = next((i for i in range(start, len(rows)) if not any(rows[i])), len(rows))
    return [r for r in rows[start:end]]


def _settle_trip():
    """Alice pays SGD, Carol pays AUD, Dave pays MYR; Bob pays Alice back inside Blue,
    Carol pays Alice some SGD back, and Dave pays Alice for Red (help, never a debt)."""
    entries = [
        bill('sgd', splits={1: 100000, 2: 50000, 3: 100000, 4: 50000}),
        bill('aud', currency='AUD', amount=117500, paid_by=3, splits={1: 58750, 3: 58750}),
        bill('myr', currency='MYR', amount=31890, paid_by=4, splits={2: 15945, 4: 15945}),
    ]
    settlements = [payback(50000), {**payback(20000), "from_id": 3}, {**payback(30000, for_id=3), "from_id": 4}]
    return entries, settlements


def test_settle_family_rows_add_up_and_match_payments():
    entries, settlements = _settle_trip()
    rows = sheet.settle_rows('Beach', entries, settlements, FAMILIES, NAMES4, RATES, NOW)
    assert rows[0][0] == 'Beach · settle in SGD'
    assert rows[2][0] == 'Rates: AUD 1.175, MYR 3.189 per SGD 1.'
    assert not any(str(r[0]).startswith('⚠️') for r in rows)
    table = _table(rows, 'Where each family stands (SGD)')
    assert table[0] == ['Family', 'Fronted', 'Share', 'Paybacks given', 'Paybacks received',
                        'Paid for others', 'Position', '']
    families = {r[0]: r for r in table[1:-2]}
    for fronted, share, given, received, behalf, position in (r[1:7] for r in families.values()):
        assert round(fronted - share + given - received - behalf - position, 2) == 0
    # Red got 300 of help from Green; the Blue-internal payback is left out.
    assert families['Red family'][5] == -300.0 and families['Green family'][5] == 300.0
    assert families['Blue family'][3:5] == [0.0, 500.0]
    assert table[-2][0] == "Total" and table[-2][6] == 0.0
    owed = sum(r[6] for r in families.values() if r[6] > 0)
    payments = _table(rows, 'Payments to make, after simplifying (SGD)')
    assert payments[0] == ['From', 'To', 'SGD', 'Made of', '', '', '', '']
    paid = sum(r[2] for r in payments[1:] if r[0] != 'Paybacks done')
    assert abs(paid - owed) <= 0.02  # one_currency rounds per payment
    assert payments[-1][:3] == ['Paybacks done', 3, 1000.0]


def test_settle_cost_per_person_keeps_currencies_apart():
    entries, settlements = _settle_trip()
    rows = sheet.settle_rows('Beach', entries, settlements, FAMILIES, NAMES4, RATES, NOW)
    table = _table(rows, 'What the trip cost each person')
    assert table[0][:6] == ['Family', 'Person', 'SGD bills', 'AUD bills', 'MYR bills', 'Total SGD']
    alice = next(r for r in table if r[1] == 'Alice')
    assert alice[2:6] == [1000.0, 587.5, '', 1500.0]
    assert table[-2][:6] == ['Total', '', 3000.0, 1175.0, 318.9, 4100.0]
    assert all(len(r) == 8 for r in rows)


def test_settle_missing_rate_says_so_and_stops():
    entries, settlements = _settle_trip()
    rows = sheet.settle_rows('Beach', entries, settlements, FAMILIES, NAMES4, {'AUD': '1.175'}, NOW)
    assert rows[2][0].startswith('MYR rate not set yet')
    assert len(rows) == 3 and all(len(r) == 8 for r in rows)
    assert sheet.settle_rows('Beach', [], [], {}, NAMES, {}, NOW)[2][0] == 'No split bills on this trip yet.'


def test_settle_inside_family_lines_kept_apart():
    rows = sheet.settle_rows('Beach', [bill(splits={1: 100, 2: 200}, amount=300)], [],
                             FAMILIES, NAMES4, {}, NOW)
    assert rows[2][0] == 'All bills are in SGD.'
    assert _table(rows, 'Payments to make, after simplifying (SGD)')[0][0] == 'Nothing left to settle between families.'
    inside = _table(rows, 'Inside families')
    assert inside[1][:4] == ['Bob', 'Alice', 2.0, 'SGD 2.00']


def test_made_of_signs_reverse_parts():
    from app.services.one_currency import Part
    parts = [Part(1, 'AUD', None, 13030, 0), Part(2, 'MYR', None, 25330, 0, reverse=True),
             Part(3, 'AUD', None, 100, 0)]
    assert sheet._made_of(parts) == 'AUD 131.30 − MYR 253.30'
    assert sheet._made_of([Part(1, 'MYR', None, 500, 0, reverse=True)]) == '− MYR 5.00'


@pytest.mark.parametrize("rates", [None, RuntimeError("read failed")])
async def test_settle_tab_failure_never_blocks_other_tabs(writing, monkeypatch, capsys, rates):
    """A failed rates read skips only the Settle tab; a missing tab is printed, not raised."""
    monkeypatch.setattr(sheet, "get_trip_rates", MagicMock(
        return_value=None, side_effect=rates if isinstance(rates, Exception) else None))
    requests = []
    transport(monkeypatch, lambda request: requests.append(request) or httpx.Response(200, json={}))
    await sheet.refresh_trip_sheet(7)
    assert len(requests) == 6  # Bills and Summary, then the Paybacks tab is still written.
    assert capsys.readouterr().out.startswith("Settle in SGD tab not updated for trip 7:")


async def test_settle_tab_missing_prints(writing, monkeypatch, capsys):
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(400 if "Settle" in request.url.path else 200, text="no\ntab")
    transport(monkeypatch, respond)
    await sheet.refresh_trip_sheet(7)
    assert len(requests) == 7
    assert capsys.readouterr().out == "Settle in SGD tab not updated for trip 7: HTTP 400: no tab\n"


def test_column_letters():
    assert [sheet._column(n) for n in (1, 8, 26, 27)] == ['A', 'H', 'Z', 'AA']


def test_unsplit_entries_listed_by_date_never_counted():
    """Every trip entry gets a row; an unsplit one is 'Not split' and moves no money."""
    split = [bill(date="2026-11-22"), bill("late", date="2026-11-24")]
    unsplit = [bill("own", date="2026-11-23", splits={}, amount=5000, paid_by=2,
                    description="my own  lunch"),
               bill("same", date="2026-11-22", splits={}, amount=700, paid_by=3)]
    rows = sheet.sheet_rows("Beach", split, [], {}, NAMES, NOW, unsplit)
    body = rows[4:]
    assert [r[0] for r in body] == ["2026-11-22", "2026-11-22", "2026-11-23", "2026-11-24"]
    assert body[1] == ["2026-11-22", "dinner with friends", "SGD", 7.0, "Carol", "–", "", "", "", "➖ Not split"]
    assert body[2][1:5] == ["my own lunch", "SGD", 50.0, "Bob"]
    # The split rows are unchanged by the unsplit ones beside them.
    assert body[0] == sheet.sheet_rows("Beach", split, [], {}, NAMES, NOW)[4]
    only = sheet.sheet_rows("Beach", [], [], {}, NAMES, NOW, unsplit[:1])
    assert only[4][-1] == "➖ Not split" and len(only) == 5


async def test_unsplit_rows_reach_the_bill_tab(writing, monkeypatch):
    import json
    sheet.get_trip_unsplit_entries.return_value = [bill("own", splits={}, description="coffee")]
    requests = []
    transport(monkeypatch, lambda request: requests.append(request) or httpx.Response(200, json={}))
    await sheet.refresh_trip_sheet(7)
    sheet.get_trip_unsplit_entries.assert_called_once_with(7)
    values = json.loads(requests[0].content)["values"]
    assert values[-1][1] == "coffee" and values[-1][9] == "➖ Not split"
    # Summary counts only split bills.
    summary = sheet.summary_rows("Beach", sheet.get_trip_split_entries.return_value, [], {}, NAMES, NOW)
    assert json.loads(requests[2].content)["values"] == summary


def test_made_of_leaves_out_passed_on_money():
    """A shortcut's middle person passing money on is not money this payer hands over."""
    from app.services.one_currency import Part
    parts = [Part(1, 'AUD', None, 7010, 0), Part(2, 'SGD', None, 5123, 0, giver=9),
             Part(3, 'AUD', None, 6020, 0), Part(4, 'MYR', None, 300, 0, reverse=True, giver=1)]
    assert sheet._made_of(parts) == 'AUD 130.30 − MYR 3.00'


def test_settle_made_of_adds_up_to_each_line_on_a_shortcut():
    """Each 'Made of' converts back to its line's SGD, to the cent per part."""
    entries, settlements = _settle_trip()
    entries = entries + [bill('chain', amount=1000, paid_by=4, splits={1: 500, 4: 500}),
                         bill('chain2', currency='AUD', amount=1175, paid_by=1, splits={3: 1175})]
    rows = sheet.settle_rows('Beach', entries, settlements, FAMILIES, NAMES4, RATES, NOW)
    for row in _table(rows, 'Payments to make, after simplifying (SGD)')[1:]:
        if row[0] == 'Paybacks done':
            continue
        total = 0
        terms = row[3].replace(' + ', '|+').replace(' − ', '|-').replace('− ', '-').split('|')
        for term in terms:
            sign = -1 if term.startswith('-') else 1
            cur, amount = term.lstrip('+-').split(' ')
            total += sign * float(amount.replace(',', '')) / (1 if cur == 'SGD' else float(RATES[cur]))
        assert abs(total - row[2]) <= 0.02, row


def test_settle_paybacks_with_no_bills_left_still_show():
    """Every split bill deleted: a payback is owed back to its giver, never hidden."""
    rows = sheet.settle_rows('Beach', [], [{**payback(500), 'from_id': 3}], FAMILIES, NAMES4, {}, NOW)
    assert not any(r[0] == 'No split bills on this trip yet.' for r in rows)
    payments = _table(rows, 'Payments to make, after simplifying (SGD)')
    assert payments[1][:3] == ['Blue family', 'Carol', 5.0]


def test_settle_fully_settled_currency_without_rate_is_left_out():
    """A settled-up currency the 💱 screen never asked a rate for doesn't stop the tab."""
    entries = [bill(splits={1: 100, 3: 200}, amount=300),
               bill('aud', currency='AUD', amount=1000, paid_by=3, splits={1: 1000})]
    settlements = [{**payback(1000), 'currency': 'AUD', 'from_id': 1, 'to_id': 3}]
    rows = sheet.settle_rows('Beach', entries, settlements, FAMILIES, NAMES4, {}, NOW)
    assert rows[2][0] == 'All bills are in SGD.'
    assert rows[3][0].startswith('AUD fully settled, with no rate stored')
    families = {r[0]: r for r in _table(rows, 'Where each family stands (SGD)')[1:-2]}
    assert families['Blue family'][6] == 2.0 and families['Red family'][6] == -2.0
    assert not any(str(r[0]).startswith('⚠️') for r in rows)
    # An open AUD payment without a rate still stops the tab.
    rows = sheet.settle_rows('Beach', entries, [], FAMILIES, NAMES4, {}, NOW)
    assert rows[2][0].startswith('AUD rate not set yet') and len(rows) == 3


def test_settle_single_foreign_currency_shows_its_rate():
    rows = sheet.settle_rows('Beach', [bill(currency='AUD', splits={1: 100, 3: 200}, amount=300)], [],
                             FAMILIES, NAMES4, RATES, NOW)
    assert rows[2][0] == 'Rates: AUD 1.175 per SGD 1.'


def test_settle_debts_before_simplifying_are_per_person_and_unmoved():
    """A chain Bob → Carol → Alice stays two lines before simplifying, in each currency."""
    entries = [bill('c', amount=1000, paid_by=3, splits={2: 1000}),
               bill('a', amount=1000, paid_by=1, splits={3: 1000}),
               bill('aud', currency='AUD', amount=1175, paid_by=1, splits={4: 1175})]
    rows = sheet.settle_rows('Beach', entries, [], FAMILIES, NAMES4, RATES, NOW)
    table = _table(rows, 'Debts before simplifying')
    assert table[0][:6] == ['From', 'Family', 'To', 'Currency', 'Amount', 'SGD']
    assert [r[:6] for r in table[1:4]] == [
        ['Bob', 'Blue family', 'Carol', 'SGD', 10.0, 10.0],
        ['Carol', 'Red family', 'Alice', 'SGD', 10.0, 10.0],
        ['Dave', 'Green family', 'Alice', 'AUD', 11.75, 10.0],
    ]
    assert table[4][0] == 'Total' and table[4][5] == 30.0
    # After simplifying, Bob's 10 to Carol and Carol's 10 to Alice don't both survive.
    after = _table(rows, 'Payments to make, after simplifying (SGD)')
    assert len([r for r in after[1:] if r[0] != 'Paybacks done']) < 3


def test_settle_debts_before_simplifying_take_paybacks_off():
    entries, settlements = _settle_trip()
    rows = sheet.settle_rows('Beach', entries, settlements, FAMILIES, NAMES4, RATES, NOW)
    table = _table(rows, 'Debts before simplifying')
    # Bob paid Alice back 500 of his 500 share: nothing left between them.
    assert not any(r[0] == 'Bob' and r[2] == 'Alice' for r in table)
    settled = sheet.settle_rows('Beach', [bill(splits={1: 100, 2: 200}, amount=300)],
                                [payback(200)], FAMILIES, NAMES4, {}, NOW)
    assert _table(settled, 'Debts before simplifying')[0][0] == 'Nobody owes anybody.'


def test_settle_styles_point_at_their_rows():
    entries, settlements = _settle_trip()
    rows, styles = sheet.settle_sheet('Beach', entries, settlements, FAMILIES, NAMES4, RATES, NOW)
    titles = [rows[i][0] for i, kind in sorted(styles.items()) if kind == 'title']
    assert titles == ['Beach · settle in SGD', 'Where each family stands (SGD)',
                      'Debts before simplifying', 'Payments to make, after simplifying (SGD)',
                      'What the trip cost each person']
    assert all(rows[i + 1][0] in ('Family', 'From') for i, k in styles.items()
               if k == 'title' and i)
    assert all(rows[i][0] in ('Total', 'Paybacks done') for i, k in styles.items() if k == 'total')
    assert all(rows[i - 1][0] in ('Family', 'From') or styles.get(i - 1) == 'title'
               for i, k in styles.items() if k == 'header')


def test_settle_format_money_cells_only():
    rows = [['Beach', '', ''], ['From', 'To', 'SGD'], ['Bob', 'Alice', 2.5], ['Paybacks done', 3, 1.0]]
    requests = sheet._settle_format(9, rows, {0: 'title', 1: 'header', 3: 'total'})
    money = [r["repeatCell"]["range"] for r in requests
             if "numberFormat" in r.get("repeatCell", {}).get("cell", {}).get("userEnteredFormat", {})]
    # The count 3 is an int and keeps its plain look; only the two amounts get decimals.
    assert [(m["startRowIndex"], m["startColumnIndex"]) for m in money] == [(2, 2), (3, 2)]
    assert requests[0]["repeatCell"]["fields"] == "userEnteredFormat"


@pytest.mark.parametrize("failure", ["missing tab", "http"])
async def test_settle_format_failure_keeps_the_figures(writing, monkeypatch, capsys, failure):
    """Figures are written first; a failed format is only printed."""
    requests = []

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"sheets": []} if failure == "missing tab" else {
                "sheets": [{"properties": {"sheetId": 1, "title": "Settle in SGD"}}]})
        if request.url.path.endswith(":batchUpdate"):
            return httpx.Response(500, text="boom")
        return httpx.Response(200, json={})
    transport(monkeypatch, respond)
    await sheet.refresh_trip_sheet(7)
    out = capsys.readouterr().out
    assert out.startswith("Settle in SGD tab not formatted for trip 7:")
    assert [r.method for r in requests][:7] == ["PUT", "POST", "PUT", "POST", "PUT", "POST", "POST"]


def test_paybacks_tab_one_row_per_bill_cleared():
    """Each bill row is its own line; # groups a payback; Cleared adds up with nothing twice."""
    import json
    from decimal import Decimal
    entries = [bill("one"), bill("two", date=date(2026, 11, 23), description="taxi\n home", paid_by=2)]
    settlements = [
        payback(100000, date=date(2026, 11, 24), paid_cents=100000, paid_currency="SGD",
                note="settle  dinner", fx_rate=None, bills=[
                    dict(transaction_id="one", for_id=2, cents=100000, payer_id=1)]),
        payback(5000, date=date(2026, 11, 25), from_id=3, currency="AUD", paid_cents=4400,
                paid_currency="SGD", note=None, fx_rate=Decimal("1.1363636"), bills=[
                    # A shortened line (ADR-0052): Bob's share of Alice's bill is paid
                    # directly, and Carol's share of Bob's taxi is the same money passed on.
                    dict(transaction_id="gone", for_id=2, cents=1500, payer_id=1),
                    dict(transaction_id="one", for_id=2, cents=3000, payer_id=1),
                    dict(transaction_id="two", for_id=3, cents=3000, payer_id=2)]),
        payback(700, date="2026-11-26", note="Bob", bills=[]),
    ]
    rows = sheet.payback_rows("Beach", entries, settlements, {}, NAMES, NOW)
    assert all(len(row) == 11 for row in rows)
    assert not any("\n" in str(cell) for row in rows for cell in row)  # One line per row.
    json.dumps(rows)  # Decimal and date must never reach the JSON body.
    assert rows[0][0] == "Beach · paybacks"
    assert rows[5][0] == "Nobody paid for another family."
    rows = rows[rows.index(["Every payback, one row per bill it cleared"] + [""] * 10) - 1:]
    assert rows[3] == ["#", "Date", "From", "To", "Payback amount", "Cur", "Bill", "Bill date",
                       "Share of", "Whole payback", "Note"]
    assert rows[4] == [1, "2026-11-24", "Bob", "Alice", 1000.0, "SGD", "dinner with friends",
                       "2026-11-22", "Bob", "SGD 1,000.00", "settle dinner"]
    # A two-currency payback: the paid side on its first row only; an offset and a deleted bill.
    assert rows[5] == [2, "2026-11-25", "Carol", "Alice", 15.0, "AUD", "(deleted bill)", "", "Bob",
                       "SGD 44.00 @ 1.1363636", ""]
    assert rows[6] == [2, "2026-11-25", "Carol", "Alice", 30.0, "AUD", "dinner with friends",
                       "2026-11-22", "Bob", "", ""]
    # The offset row's money is already in the direct rows: words only, never the column.
    assert rows[7] == [2, "2026-11-25", "Carol", "Alice", "", "AUD",
                       "taxi home (offset via Bob 30.00)", "2026-11-23", "Carol", "", ""]
    # Cents beyond the direct rows get their own row, so the column still adds up.
    assert rows[8] == [2, "2026-11-25", "Carol", "Alice", 5.0, "AUD",
                       "– not tied to a bill (overpaid, owed back)", "", "", "", ""]
    # An old payback with no paid side read falls back to its cleared amount.
    assert rows[9] == [3, "2026-11-26", "Bob", "Alice", 7.0, "SGD",
                       "– no bill rows saved (clears the line's oldest open bills)", "", "",
                       "SGD 7.00", "Bob"]
    assert len(rows) == 10
    for currency in ("SGD", "AUD"):
        shown = sum(round(r[4] * 100) for r in rows[4:] if r[5] == currency and r[4] != "")
        assert shown == sum(s["cents"] for s in settlements if s["currency"] == currency)


def test_paybacks_tab_empty_and_unknown_names():
    rows = sheet.payback_rows("Beach", [], [], {}, {}, NOW)
    assert rows[5][0] == "Nobody paid for another family."
    assert rows[-1] == ["No paybacks on this trip yet."] + [""] * 10
    rows = sheet.payback_rows("Beach", [], [payback(100, date="2026-11-22", from_id=9)], {}, {}, NOW)
    assert rows[-1][2:4] == ["Person 9", "Person 1"]


def test_paybacks_tab_says_who_to_pay_back_outside_the_bot():
    """Help to another family is listed with its payback numbers; help inside one is not."""
    entries = [bill(splits={2: 100, 3: 200, 4: 300}), bill("aud", currency="AUD", splits={4: 400})]
    # Bob (Blue) pays Alice for Carol (Blue, own family) and for Dave (Red, another family).
    settlements = [payback(150, for_id=3, date="2026-11-23"), payback(200, for_id=4, date="2026-11-23"),
                   payback(400, for_id=4, currency="AUD", date="2026-11-24"),
                   payback(100, for_id=4, date="2026-11-25")]
    families = {2: "Blue", 3: "Blue", 4: "Red"}
    names = {**NAMES, 4: "Dave"}
    rows = sheet.payback_rows("Beach", entries, settlements, families, names, NOW)
    assert rows[3][0] == "Who to pay back outside the bot"
    assert rows[5:9] == [
        ["Family", "Pay back to", "Amount", "Cur", "Paid for you in payback #"] + [""] * 6,
        ["Red family", "Bob", 4.0, "AUD", "3"] + [""] * 6,
        ["Red family", "Bob", 3.0, "SGD", "2, 4"] + [""] * 6,
        [""] * 11]
    # The same figures as the Summary tab, so the two never disagree.
    other, _ = sheet.behalf_totals(entries, families, settlements, "SGD")
    assert other == {(2, ("family", "Red")): 300}


async def test_paybacks_tab_missing_only_prints(writing, monkeypatch, capsys):
    """A workbook with no Paybacks tab keeps every other tab written."""
    requests = []
    def respond(request):
        requests.append(request)
        if "Paybacks" in request.url.path:
            return httpx.Response(400, text="no\ntab")
        return httpx.Response(200, json={})
    transport(monkeypatch, respond)
    await sheet.refresh_trip_sheet(7)
    assert [r for r in requests if "Paybacks" in r.url.path] == [requests[-1]]
    assert capsys.readouterr().out.endswith("Paybacks tab not updated for trip 7: HTTP 400: no tab\n")


def test_supplied_money_is_shown_once_and_never_credited_to_a_relative():
    """#200: Bob (Blue) supplied 7.00 for the Reds' line to Alice: two paybacks, one record.
    Dave's name is on them, but Dave helped nobody, and no SGD bill is needed to show it."""
    names, families = {**NAMES, 4: "Dave", 5: "Erin"}, {2: "Blue", 4: "Red", 5: "Red"}
    entries = [bill(currency="AUD", amount=500, splits={4: 300, 5: 200}),
               bill("idr", currency="IDR", amount=9000, splits={5: 9000})]
    link = dict(supplied_payment_id=42, supplied_by_id=2, supplied_for_id=4, supplied_cents=700,
                supplied_currency="SGD")
    settlements = [payback(500, from_id=4, currency="AUD", date="2026-11-23", **link),
                   payback(9000, from_id=4, currency="IDR", date="2026-11-23", **link)]
    rows = sheet.payback_rows("Beach", entries, settlements, families, names, NOW)
    assert rows[6:8] == [["Red family", "Bob", 7.0, "SGD", "1, 2"] + [""] * 6, [""] * 11]
    summary = sheet.summary_rows("Beach", entries, settlements, families, names, NOW)
    assert ["Bob", "Red family", 7.0, "", ""] in summary
    assert not any(row[0] == "Dave" for row in summary)
    # Money supplied inside the family is that relative's help, not something to pay back outside.
    inside = [{**s, "supplied_by_id": 5} for s in settlements]
    assert sheet.payback_rows("Beach", entries, inside, families, names, NOW)[5][0] == "Nobody paid for another family."
    assert ["Erin", "Dave", 7.0, "", ""] in sheet.summary_rows("Beach", entries, inside, families, names, NOW)
    # The settle tab's own check still agrees with /trip_bals.
    from decimal import Decimal
    settle = sheet.settle_rows("Beach", entries, settlements, families, names,
                               {"AUD": Decimal(1), "IDR": Decimal(100)}, NOW)
    assert not any("⚠️" in str(cell) for row in settle for cell in row)


def test_paybacks_screen_names_the_supplier():
    """/trip_bals "View paybacks": whose money it was on each payback, the total once, in SGD."""
    from app.services.balances import balance_currencies, trip_payback_lines
    names, families = {**NAMES, 4: "Dave"}, {2: "Blue", 4: "Red"}
    entries = [bill(currency="AUD", splits={4: 500})]
    settlements = [payback(500, from_id=4, currency="AUD", date="2026-11-23", supplied_payment_id=42,
                           supplied_by_id=2, supplied_for_id=4, supplied_cents=450, supplied_currency="SGD")]
    assert balance_currencies(entries, settlements, []) == ["AUD", "SGD"]
    assert trip_payback_lines(entries, names, families, "AUD", settlements)[0] == (
        "• Dave paid Alice AUD 5.00, 23 Nov, with Bob's money")
    assert "• Bob paid SGD 4.50 for Red family" in trip_payback_lines(entries, names, families, "SGD", settlements)
