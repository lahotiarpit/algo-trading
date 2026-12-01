from datetime import date

import pytest

from services.instrument_sync import sync
from tests.conftest import q
from services.instrument_sync.sync import fno_underlying_tokens, load_nifty200, normalize

TODAY = date(2026, 12, 1)


def raw(token, exchange, symbol, itype, segment, name="", expiry="", strike=0, lot=1):
    return {"instrument_token": token, "exchange_token": token // 256, "exchange": exchange,
            "tradingsymbol": symbol, "name": name, "instrument_type": itype, "segment": segment,
            "expiry": expiry, "strike": strike, "lot_size": lot, "tick_size": 0.05, "last_price": 0}


MASTER = [
    raw(256265, "NSE", "NIFTY 50", "EQ", "INDICES", "NIFTY 50"),
    raw(738561, "NSE", "RELIANCE", "EQ", "NSE", "RELIANCE INDUSTRIES"),
    raw(2953217, "NSE", "TCS", "EQ", "NSE", "TATA CONSULTANCY SERV"),
    raw(1001, "NFO", "NIFTY26DECFUT", "FUT", "NFO-FUT", "NIFTY", date(2026, 12, 29), lot=75),
    raw(1002, "NFO", "RELIANCE26DECFUT", "FUT", "NFO-FUT", "RELIANCE", date(2026, 12, 29), lot=500),
    raw(1003, "NFO", "RELIANCE26DEC1400CE", "CE", "NFO-OPT", "RELIANCE", date(2026, 12, 29), 1400, 500),
    raw(1004, "NFO", "TCS26NOVFUT", "FUT", "NFO-FUT", "TCS", date(2026, 11, 25), lot=175),  # expired
    raw(9999, "BSE", "RELIANCE", "EQ", "BSE"),
]


def test_normalize_filters_and_maps_derivative_fields():
    rows = {r.instrument_token: r for r in normalize(MASTER, ["NSE", "NFO"])}
    assert 9999 not in rows
    ce = rows[1003]
    assert (ce.underlying, ce.option_type, ce.strike, ce.expiry, ce.lot_size) == ("RELIANCE", "CE", 1400.0, date(2026, 12, 29), 500)
    assert rows[738561].underlying is None and rows[738561].strike is None


def test_normalize_dedupes_same_symbol_keeping_newest_token():
    rows = normalize([raw(5, "NSE", "ABC", "EQ", "NSE"), raw(7, "NSE", "ABC", "EQ", "NSE")], ["NSE"])
    assert [r.instrument_token for r in rows] == [7]


def test_fno_underlyings_map_to_cash_and_index_and_skip_expired():
    m = fno_underlying_tokens(normalize(MASTER, ["NSE", "NFO"]), TODAY)
    assert m == {"NIFTY": 256265, "RELIANCE": 738561}  # TCS only has an expired future


def test_load_nifty200(tmp_path):
    p = tmp_path / "n200.csv"
    p.write_text("Company Name,Industry,Symbol,Series,ISIN Code\n"
                 "Reliance,Oil Gas & Consumable Fuels,RELIANCE,EQ,X\nGhost,IT,GHOST,EQ,Y\n")
    members, sectors, missing = load_nifty200(p, normalize(MASTER, ["NSE"]))
    assert members == {"RELIANCE": 738561}
    assert sectors[738561] == "Oil Gas & Consumable Fuels"
    assert missing == ["GHOST"]


# ---------------------------------------------------------------------------
# Integration: real Postgres, separate trading_test database, fake Kite.
# ---------------------------------------------------------------------------
class FakeKite:
    def __init__(self, master):
        self.master = master

    def instruments(self, exchange):
        return [r for r in self.master if r["exchange"] == exchange]


def test_sync_end_to_end_and_idempotent(test_db, monkeypatch):
    monkeypatch.setattr(sync, "ist_today", lambda: TODAY)
    monkeypatch.setattr(sync, "NIFTY200_CSV", sync.ROOT / "does-not-exist.csv")
    monkeypatch.setattr(sync, "NIFTY500_SECTORS_CSV", sync.ROOT / "does-not-exist.csv")

    s1 = sync.run(kite=FakeKite(MASTER), conn=test_db)
    assert s1["instruments"]["inserted"] == 7
    assert s1["fno_stocks_without_sector"] == ["RELIANCE"]  # index NIFTY is exempt
    assert q(test_db, "SELECT active FROM instrument WHERE instrument_token = 1004") == [(False,)]
    assert {t for (t,) in q(test_db, "SELECT instrument_token FROM universe_member "
                                     "WHERE universe='FNO_UNDERLYINGS' AND valid_to IS NULL")} == {256265, 738561}
    assert q(test_db, "SELECT count(*) FROM universe_member WHERE universe='FNO_CONTRACTS'") == [(3,)]

    # Second run: nothing new.
    s2 = sync.run(kite=FakeKite(MASTER), conn=test_db)
    assert s2["instruments"]["inserted"] == 0
    assert s2["universe_FNO_UNDERLYINGS"] == {"members": 2, "joined": 0, "left": 0}

    # RELIANCE future delisted and symbol TCS re-issued under a new token.
    later = [r for r in MASTER if r["instrument_token"] not in (1002, 1003, 2953217)]
    later.append(raw(3000000, "NSE", "TCS", "EQ", "NSE"))
    s3 = sync.run(kite=FakeKite(later), conn=test_db)
    assert q(test_db, "SELECT active FROM instrument WHERE instrument_token IN (1002, 2953217) ORDER BY 1") == [(False,), (False,)]
    assert q(test_db, "SELECT active FROM instrument WHERE instrument_token = 3000000") == [(True,)]
    assert s3["universe_FNO_UNDERLYINGS"]["left"] == 1  # RELIANCE has no live future any more
    assert q(test_db, "SELECT valid_to FROM universe_member WHERE instrument_token = 738561 "
                      "AND universe='FNO_UNDERLYINGS'") == [(TODAY,)]
    assert q(test_db, "SELECT status FROM sync_run ORDER BY id") == [("SUCCESS",)] * 3


def test_sector_file_fills_sector_without_joining_universe(test_db, monkeypatch, tmp_path):
    p500 = tmp_path / "n500.csv"
    p500.write_text("Company Name,Industry,Symbol,Series,ISIN Code\nTCS,Information Technology,TCS,EQ,X\n")
    monkeypatch.setattr(sync, "ist_today", lambda: TODAY)
    monkeypatch.setattr(sync, "NIFTY200_CSV", tmp_path / "missing.csv")
    monkeypatch.setattr(sync, "NIFTY500_SECTORS_CSV", p500)
    s = sync.run(kite=FakeKite(MASTER), conn=test_db)
    assert s["nifty500_sectors"] == 1
    assert q(test_db, "SELECT sector FROM instrument WHERE instrument_token = 2953217") == [("Information Technology",)]
    assert q(test_db, "SELECT count(*) FROM universe_member WHERE universe = 'NIFTY200'") == [(0,)]


def test_empty_master_is_refused(test_db):
    with pytest.raises(RuntimeError, match="empty"):
        sync.run(kite=FakeKite([]), conn=test_db)


def test_is_common_stock_filters_etfs_and_series():
    from services.instrument_sync.sync import is_common_stock
    rows = normalize([
        raw(1, "NSE", "RELIANCE", "EQ", "NSE", "RELIANCE INDUSTRIES"),
        raw(2, "NSE", "NIFTYBEES", "EQ", "NSE", "NIPPON INDIA ETF NIFTY BEES"),
        raw(3, "NSE", "EMBASSY", "EQ", "NSE", "EMBASSY OFFICE PARKS REIT"),
        raw(4, "NSE", "ABC-BE", "EQ", "NSE", "ABC LTD"),
        raw(5, "NSE", "IT", "EQ", "NSE", "KOTAK NIFTY IT ETF"),
        raw(6, "NSE", "NIFTY 50", "EQ", "INDICES", "NIFTY 50"),
    ], ["NSE"])
    assert {r.tradingsymbol for r in rows if is_common_stock(r)} == {"RELIANCE"}
