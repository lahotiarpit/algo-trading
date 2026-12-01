import pytest

from shared.broker.paper import PaperBroker, PaperConfig
from shared.models.orders import OrderRequest, OrderState, OrderType, Side

TOKEN = 123


def broker(**kw) -> PaperBroker:
    return PaperBroker(PaperConfig(spread_bps=0, slippage_bps=0, charges_pct=0, **kw))


def test_market_order_fills_with_adverse_costs():
    b = PaperBroker(PaperConfig(spread_bps=10, slippage_bps=5, charges_pct=0))
    b.on_price(TOKEN, 1000)
    o = b.place_order(OrderRequest(TOKEN, Side.BUY, 10, OrderType.MARKET))
    assert o.state is OrderState.FILLED
    assert o.average_price == pytest.approx(1001.0)  # 5bps half-spread + 5bps slippage


def test_limit_order_waits_until_price_reached():
    b = broker()
    b.on_price(TOKEN, 1010)
    o = b.place_order(OrderRequest(TOKEN, Side.BUY, 10, OrderType.LIMIT, limit_price=1000))
    assert o.state is OrderState.OPEN
    b.on_price(TOKEN, 999)
    assert o.state is OrderState.FILLED
    assert o.average_price == 999


def test_stop_market_triggers():
    b = broker()
    b.on_price(TOKEN, 1000)
    o = b.place_order(OrderRequest(TOKEN, Side.SELL, 5, OrderType.SL_M, trigger_price=980))
    b.on_price(TOKEN, 985)
    assert o.state is OrderState.OPEN
    b.on_price(TOKEN, 979)
    assert o.state is OrderState.FILLED


def test_client_order_id_is_idempotent():
    b = broker()
    req = OrderRequest(TOKEN, Side.BUY, 10, OrderType.LIMIT, limit_price=900)
    assert b.place_order(req).order_id == b.place_order(req).order_id
    assert len(b.get_orders()) == 1


def test_round_trip_pnl_and_fees():
    b = PaperBroker(PaperConfig(spread_bps=0, slippage_bps=0, charges_pct=0.1))
    b.on_price(TOKEN, 100)
    b.place_order(OrderRequest(TOKEN, Side.BUY, 100, OrderType.MARKET))
    b.on_price(TOKEN, 110)
    b.place_order(OrderRequest(TOKEN, Side.SELL, 100, OrderType.MARKET))
    pos = b._positions[TOKEN]
    assert pos.quantity == 0
    fees = 100 * 100 * 0.001 + 100 * 110 * 0.001
    assert pos.realised_pnl == pytest.approx(1000 - fees)
    assert b.cash == pytest.approx(1_000_000 + 1000 - fees)
    assert b.get_positions() == {}


def test_partial_fills_complete_over_ticks():
    b = broker(partial_fill_prob=1.0)
    b.on_price(TOKEN, 100)
    o = b.place_order(OrderRequest(TOKEN, Side.BUY, 100, OrderType.MARKET))
    assert o.state is OrderState.PARTIALLY_FILLED
    for _ in range(200):
        if o.state is OrderState.FILLED:
            break
        b.on_price(TOKEN, 100)
    assert o.state is OrderState.FILLED
    assert o.filled_quantity == 100
    assert sum(f.quantity for f in o.fills) == 100
    assert len(o.fills) > 1


def test_rejection_and_cancel():
    b = broker(reject_prob=1.0)
    o = b.place_order(OrderRequest(TOKEN, Side.BUY, 1, OrderType.MARKET))
    assert o.state is OrderState.REJECTED

    b2 = broker()
    o2 = b2.place_order(OrderRequest(TOKEN, Side.BUY, 1, OrderType.LIMIT, limit_price=50))
    assert b2.cancel_order(o2.order_id).state is OrderState.CANCELLED
    b2.on_price(TOKEN, 40)
    assert o2.filled_quantity == 0


def test_invalid_requests_rejected_at_construction():
    with pytest.raises(ValueError):
        OrderRequest(TOKEN, Side.BUY, 0, OrderType.MARKET)
    with pytest.raises(ValueError):
        OrderRequest(TOKEN, Side.BUY, 1, OrderType.LIMIT)
