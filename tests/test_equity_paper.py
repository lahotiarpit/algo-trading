from services.options.equity_paper import exit_reason, fees, split


def test_split_and_exit_rules():
    assert split(100, 2) == [50, 50] and split(101, 2) == [51, 50]
    assert exit_reason(177, 200, 178, "10:00", False) == "STOP"
    assert exit_reason(200, 200, 178, "15:25", False) == "TARGET"
    assert exit_reason(190, 200, 178, "15:25", False) is None            # held overnight
    assert exit_reason(190, 200, 178, "15:25", True) == "SQUARE_OFF"


def test_fees_delivery_vs_intraday():
    deliv, intra = fees(18800, 20000, False), fees(18800, 20000, True)
    assert 55 < deliv < 62 and 18 < intra < 23                           # STT 0.1% both sides + DP vs capped brokerage


def test_short_exit_rules_mirror_long():
    from services.options.equity_paper import exit_reason
    assert exit_reason(206.5, 200.0, 206.0, "11:00", True, -1) == "STOP"       # price rose to the stop
    assert exit_reason(199.9, 200.0, 206.0, "11:00", True, -1) == "TARGET"     # fell to the target
    assert exit_reason(203.0, 200.0, 206.0, "11:00", True, -1) is None
    assert exit_reason(203.0, 200.0, 206.0, "15:20", True, -1) == "SQUARE_OFF"


def test_short_leg_pnl_and_fees(test_db):
    from services.options.equity_paper import close_leg, fees
    conn = test_db
    conn.autocommit = True
    tid = conn.execute("""INSERT INTO equity_paper_trade (tradingsymbol, instrument_token, qty, entry_limit, entry_price,
                              stop_price, target_price, intraday, status, side)
                          VALUES ('UNIONBANK', 1, 100, 204, 204, 206, 200, true, 'OPEN', 'SHORT') RETURNING id""").fetchone()[0]
    pnl = close_leg(conn, tid, 200.0, "TARGET")
    f = fees(20000.0, 20400.0, True)                     # bought back 100 @ 200, sold 100 @ 204
    assert pnl == round(400 - f, 2) and 0 < f < 30
    body = conn.execute("SELECT body FROM alert_outbox WHERE kind = 'paper_equity'").fetchone()[0]
    assert "BUY-BACK" in body and "UNIONBANK" in body


def test_square_off_time_follows_module_setting(monkeypatch):
    from services.options import equity_paper as ep
    monkeypatch.setattr(ep, "SQUARE_OFF", "15:15")
    assert ep.exit_reason(100, 110, 90, "15:15", True) == "SQUARE_OFF"
    assert ep.exit_reason(100, 110, 90, "15:14", True) is None


def _bar(hhmm, o, h, lo, c=None, day="2026-12-18"):
    from datetime import datetime
    from services.options.equity_paper import IST
    return {"date": datetime.fromisoformat(f"{day} {hhmm}").replace(tzinfo=IST), "open": o, "high": h, "low": lo,
            "close": c if c is not None else o}


def test_replay_exit_takes_the_first_rule_exit():
    from services.options.equity_paper import replay_exit
    bars = [_bar("14:25", 4245, 4245.4, 4229.0), _bar("14:30", 4249, 4249.7, 4224.8), _bar("15:15", 4250, 4255, 4245)]
    px, why, at = replay_exit(bars, 4228.6, 4298.8, -1, True, "15:15")            # short: target below
    assert (px, why, at.strftime("%H:%M")) == (4228.6, "TARGET", "14:30")
    bars = [_bar("14:55", 2047, 2054, 2045.4), _bar("15:00", 2047, 2061.1, 2045.9)]
    assert replay_exit(bars, 1996.5, 2058.9, -1, True, "15:15")[:2] == (2058.9, "STOP")
    bars = [_bar("15:10", 303.6, 303.95, 303.6), _bar("15:15", 303.8, 303.85, 302.75)]
    assert replay_exit(bars, 309.1, 299.8, 1, True, "15:15")[:2] == (303.8, "SQUARE_OFF")
    assert replay_exit(bars, 309.1, 299.8, 1, False, "15:15") is None             # held overnight: no square-off


def test_replay_exit_is_pessimistic():
    from services.options.equity_paper import replay_exit
    both = [_bar("11:00", 100, 111, 89)]
    assert replay_exit(both, 110, 90, 1, True, "15:15")[:2] == (90, "STOP")      # touched both: count the stop
    gap = [_bar("11:00", 85, 86, 84)]
    assert replay_exit(gap, 110, 90, 1, True, "15:15")[:2] == (85, "STOP")       # opened through the stop


def test_settle_missed_closes_intraday_leg_in_its_entry_session(test_db, monkeypatch):
    from datetime import datetime
    from services.options import equity_paper as ep
    monkeypatch.setattr(ep, "SQUARE_OFF", "15:15")
    conn = test_db
    conn.autocommit = True
    entry = datetime(2026, 12, 18, 11, 0, tzinfo=ep.IST)
    tid = conn.execute("""INSERT INTO equity_paper_trade (tradingsymbol, instrument_token, qty, entry_limit, entry_price,
                              entry_at, stop_price, target_price, intraday, status, side)
                          VALUES ('NATIONALUM', 7, 322, 303.2, 303.05, %s, 299.8, 309.1, true, 'OPEN', 'LONG')
                          RETURNING id""", (entry,)).fetchone()[0]
    asked = []

    class K:
        def historical_data(self, token, start, end, interval):
            asked.append((token, start, end, interval))
            return [_bar("15:10", 303.6, 303.95, 303.6), _bar("15:15", 303.8, 303.85, 302.75)]

    since, now = datetime(2026, 12, 18, 14, 27, tzinfo=ep.IST), datetime(2026, 12, 19, 13, 56, tzinfo=ep.IST)
    assert ep.settle_missed(conn, K(), [tid], since, now) == 1
    assert asked[0][0] == 7 and asked[0][1] == datetime(2026, 12, 18, 14, 25) and asked[0][3] == "5minute"
    assert asked[0][2] == datetime(2026, 12, 18, 15, 30)                         # only the entry session
    px, why, at, fee, pnl, status = conn.execute("SELECT exit_price, exit_reason, exit_at, fees, pnl, status "
                                                  "FROM equity_paper_trade WHERE id=%s", (tid,)).fetchone()
    assert (float(px), why, status) == (303.8, "SQUARE_OFF", "CLOSED")
    assert at.astimezone(ep.IST).strftime("%d %H:%M") == "18 15:15"
    assert float(fee) == ep.fees(303.05 * 322, 303.8 * 322, True)               # intraday charges, not delivery
    body = conn.execute("SELECT body FROM alert_outbox WHERE kind = 'paper_equity'").fetchone()[0]
    assert "settled late" in body
