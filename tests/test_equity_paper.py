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
