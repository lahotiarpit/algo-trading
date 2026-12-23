"""Price-data adapters for Indian brokers, one file per broker. The file name is the INDIA_BROKER setting.

An adapter module defines:
  LABEL       name shown to the user, e.g. "Kite"
  LOGIN_HELP  the command that logs in ("" if none is needed)
  LOGIN_NOTE  when the login lapses, for the reminder ("" if none)
  login_ok()  True if a login is stored and not past its expiry; quick, no network, never raises
  connect()   a client with the read-only calls below; raises BrokerAuthError if there is no login

Client calls. Same arguments and result shapes as Kite Connect, whatever the broker's own API returns:
  instruments(exchange)   exchange "NSE", "NFO", "BFO", "MCX"... -> list of dicts: instrument_token (int, the
                          broker's own stable number), exchange_token, exchange, tradingsymbol, name, segment
                          ("NSE", "INDICES", "NFO-FUT", "NFO-OPT", "MCX-FUT"...), instrument_type
                          ("EQ", "FUT", "CE", "PE"), expiry (date or ""), strike, lot_size, tick_size
  historical_data(instrument_token, from_date, to_date, interval)   interval "minute", "5minute", "day" ->
                          dicts with date (aware datetime, bar START), open, high, low, close, volume, oldest
                          first. Prices adjusted for splits and bonuses. Up to 2000 days of daily, 100 of
                          5-minute and 60 of 1-minute bars per call: split the request if the broker allows less.
  quote(["NSE:INFY"])     -> {"NSE:INFY": {instrument_token, last_price, volume, last_trade_time, ohlc: {open,
                          high, low, close = PREVIOUS day's close}, depth: {buy: [{price, quantity}], sell:
                          [...]}}}. Up to 500 keys; unknown keys left out.
  ltp(["NSE:INFY"])       -> {"NSE:INFY": {instrument_token, last_price}}
  order_margins(orders)   optional; only the commodity ledger uses it, and it manages without

Raise shared.broker.errors.LoginRejected when the broker says the login has ended. Put "too many requests" in
the error when its rate limit is hit, so that callers wait and retry. Use Kite's symbols: "NIFTY 50" for the
index, "NIFTY26DECFUT" style for contracts. Check a new adapter with:
  .venv/bin/python -m shared.broker.market check
"""
