"""Exit orders must be chased, retried with backoff, and routed to the exchange the position is held on.

Also locks down the operator dashboard: the repository's default token and URL-only shortcuts must
never authorise a network client, and the real-order test endpoint is off unless explicitly enabled.
"""
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from apex3.config import AppConfig
from apex3.dashboard.app import create_app
from apex3.models import (
    InstrumentInfo,
    OrderRequest,
    OrderState,
    OrderStatus,
    OrderType,
    PositionState,
    Product,
    Quote,
    Side,
)
from apex3.reconciliation.state_machine import PositionPhase
from apex3.strategy.engine import StrategyEngine

IST = ZoneInfo("Asia/Kolkata")
EXTERNAL = {"REMOTE_ADDR": "203.0.113.50"}


def _engine_with_exiting_position(now, symbol="RELIANCE", qty=25):
    broker = MagicMock()
    broker.is_session_valid.return_value = True
    engine = StrategyEngine(AppConfig(), broker, MagicMock())
    pos = engine.state_machine.get_or_create_position(symbol)
    pos.side = Side.BUY
    pos.quantity = qty
    pos.average_entry = 2500.0
    pos.initial_stop_price = 2480.0
    pos.current_stop_price = 2480.0
    pos.phase = PositionPhase.EXITING
    pos.exit_order_id = "EXIT_1"
    broker.get_positions.return_value = [PositionState(symbol=symbol, quantity=qty, average_entry=2500.0)]
    broker.get_instrument_info.return_value = InstrumentInfo(symbol=symbol, exchange="NSE", lot_size=1, tick_size=0.05)
    broker.get_quote.return_value = Quote(
        symbol=symbol, exchange="NSE", last_price=2470.0, bid=2469.8, ask=2470.2,
        volume=50000, timestamp=now, is_fresh=True,
    )
    return engine, broker, pos


def test_resting_exit_order_is_cancelled_and_repriced_after_timeout():
    """A SELL limit left behind by a falling market must not sit unfilled until the 14:55 flatten."""
    now = datetime(2026, 3, 20, 10, 15, tzinfo=IST)
    engine, broker, pos = _engine_with_exiting_position(now)

    state = {"status": OrderStatus.OPEN}

    def order_status(order_id):
        if order_id == "EXIT_1":
            return OrderState(
                order_id="EXIT_1",
                request=OrderRequest(symbol="RELIANCE", side=Side.SELL, quantity=25, order_type=OrderType.LIMIT, price=2495.0),
                status=state["status"],
                filled_quantity=0,
                pending_quantity=25 if state["status"] == OrderStatus.OPEN else 0,
            )
        return OrderState(
            order_id=order_id,
            request=OrderRequest(symbol="RELIANCE", side=Side.SELL, quantity=25, order_type=OrderType.LIMIT),
            status=OrderStatus.OPEN, filled_quantity=0, pending_quantity=25,
        )

    broker.get_order_status.side_effect = order_status
    broker.cancel_order.side_effect = lambda oid: state.update(status=OrderStatus.CANCELLED)
    placed = []
    broker.place_order.side_effect = lambda req: placed.append(req) or f"EXIT_{len(placed) + 1}"

    # First sighting: order is merely resting, nothing is cancelled or re-sent yet.
    engine.evaluate_step(now)
    assert placed == [] and broker.cancel_order.call_count == 0
    assert pos.exit_order_id == "EXIT_1"

    # Still resting well past the reprice window: cancel, confirm, re-price off the fresh bid.
    engine.evaluate_step(now + timedelta(seconds=15))
    broker.cancel_order.assert_called_once_with("EXIT_1")
    assert len(placed) == 1
    assert placed[0].side == Side.SELL and placed[0].quantity == 25
    assert placed[0].price < 2470.0, "re-priced exit must be marketable against the current bid, not the old limit"
    assert pos.exit_order_id == "EXIT_2" and pos.phase == PositionPhase.EXITING


def test_rejected_exit_retries_back_off_instead_of_spamming_orders():
    """A persistently rejected exit must not place a new order on every engine cycle."""
    now = datetime(2026, 3, 20, 10, 15, tzinfo=IST)
    engine, broker, pos = _engine_with_exiting_position(now)
    broker.get_order_status.side_effect = lambda oid: OrderState(
        order_id=oid,
        request=OrderRequest(symbol="RELIANCE", side=Side.SELL, quantity=25),
        status=OrderStatus.REJECTED, filled_quantity=0, pending_quantity=25,
    )
    placed = []
    broker.place_order.side_effect = lambda req: placed.append(req) or f"RETRY_{len(placed)}"

    for i in range(20):  # twenty 0.5s cycles = 10 seconds of a rejecting broker
        engine.evaluate_step(now + timedelta(seconds=0.5 * i))

    assert 1 <= len(placed) <= 5, f"expected backoff, got {len(placed)} orders in 10s"
    assert pos.quantity == 25 and pos.phase == PositionPhase.EXITING


def test_stale_option_quote_prices_exit_off_market_not_entry_premium():
    """After a stop-out the option trades far below entry; a stale quote must not anchor the SELL at entry."""
    broker = MagicMock()
    engine = StrategyEngine(AppConfig(), broker, MagicMock())
    broker.get_instrument_info.return_value = InstrumentInfo(symbol="RELIANCE26DEC1200CE", exchange="NFO", tick_size=0.05)
    broker.get_quote.return_value = Quote(
        symbol="RELIANCE26DEC1200CE", exchange="NFO", last_price=30.0, bid=29.5, ask=30.5,
        volume=1000, timestamp=datetime.now(IST) - timedelta(seconds=40), is_fresh=False,
    )
    req = engine._create_exit_order_request(
        symbol="RELIANCE26DEC1200CE", side=Side.SELL, quantity=500, tag="T",
        current_price=45.0, exchange="NFO", product=Product.NRML,
    )
    assert req.price < 29.5, f"exit limit {req.price} must be below the last known bid, not near entry 45.0"
    assert req.exchange == "NFO" and req.product == Product.NRML


def test_triggered_unfilled_option_sl_is_exited_on_nfo_nrml():
    """A triggered catastrophic SL that the market gapped through must be chased on NFO/NRML, not NSE/MIS."""
    now = datetime(2026, 3, 20, 10, 20, tzinfo=IST)
    broker = MagicMock()
    broker.is_session_valid.return_value = True
    engine = StrategyEngine(AppConfig(), broker, MagicMock())
    sym = "RELIANCE26MAR1200CE"
    pos = engine.state_machine.get_or_create_position(sym)
    pos.side = Side.BUY
    pos.quantity = 500
    pos.average_entry = 45.0
    pos.exchange = "NFO"
    pos.product = Product.NRML
    pos.is_option = True
    pos.underlying_symbol = "RELIANCE"
    pos.underlying_side = Side.BUY
    pos.phase = PositionPhase.OPEN_PROTECTED
    pos.protective_order_id = "OSL_1"
    pos.current_stop_price = 29.25

    broker.get_positions.return_value = [
        PositionState(symbol=sym, quantity=500, average_entry=45.0, exchange="NFO", product=Product.NRML)
    ]
    broker.get_instrument_info.return_value = InstrumentInfo(symbol=sym, exchange="NFO", lot_size=500, tick_size=0.05)
    quote_calls = []

    def get_quote(symbol, exchange="NSE"):
        quote_calls.append((symbol, exchange))
        return Quote(symbol=symbol, exchange=exchange, last_price=20.0, bid=19.9, ask=20.1,
                     volume=5000, timestamp=now, is_fresh=True)

    broker.get_quote.side_effect = get_quote
    sl_state = {"status": OrderStatus.OPEN}
    broker.get_order_status.side_effect = lambda oid: OrderState(
        order_id=oid,
        request=OrderRequest(symbol=sym, exchange="NFO", side=Side.SELL, quantity=500, order_type=OrderType.SL,
                             price=28.35, trigger_price=29.25, product=Product.NRML),
        status=sl_state["status"] if oid == "OSL_1" else OrderStatus.OPEN,
        filled_quantity=0, pending_quantity=500,
    )
    broker.cancel_order.side_effect = lambda oid: sl_state.update(status=OrderStatus.CANCELLED)
    placed = []
    broker.place_order.side_effect = lambda req: placed.append(req) or "EMG_1"

    engine.evaluate_step(now)

    assert (sym, "NFO") in quote_calls, "the option itself must be quoted on NFO"
    assert len(placed) == 1
    assert placed[0].exchange == "NFO" and placed[0].product == Product.NRML
    assert placed[0].side == Side.SELL and placed[0].quantity == 500
    assert pos.phase == PositionPhase.EXITING


# ── Dashboard lock-down ─────────────────────────────────────────────────────────────────────────

def _dashboard(monkeypatch, env_token=None):
    if env_token is None:
        monkeypatch.delenv("DASHBOARD_API_TOKEN", raising=False)
    else:
        monkeypatch.setenv("DASHBOARD_API_TOKEN", env_token)
    cfg = AppConfig()
    object.__setattr__(cfg.dashboard, "host", "0.0.0.0")
    broker = MagicMock()
    broker.is_session_valid.return_value = True
    engine = StrategyEngine(cfg, broker, MagicMock())
    return create_app(engine, cfg, MagicMock()).test_client(), broker


def test_repository_default_token_is_never_accepted(monkeypatch):
    for env_token in (None, "apex3_operator_live_2026"):
        client, _ = _dashboard(monkeypatch, env_token)
        r = client.post(
            "/api/pause", json={"pause": False},
            headers={"X-Operator-Token": "apex3_operator_live_2026", "Origin": "http://localhost"},
            environ_overrides=EXTERNAL,
        )
        assert r.status_code == 401
        page = client.get("/", environ_overrides=EXTERNAL).get_data(as_text=True)
        assert "apex3_operator_live_2026" not in page


def test_auth_query_shortcut_does_not_authorise(monkeypatch):
    client, _ = _dashboard(monkeypatch, "s3cret-operator-token")
    client.get("/?auth=success", environ_overrides=EXTERNAL)
    client.get("/?auth=already_active", environ_overrides=EXTERNAL)
    assert client.get("/api/status", environ_overrides=EXTERNAL).status_code == 401


def test_failed_oauth_callback_neither_authorises_nor_leaks_token(monkeypatch):
    client, _ = _dashboard(monkeypatch, "s3cret-operator-token")
    res = client.get("/auth/callback?request_token=junk", environ_overrides=EXTERNAL)
    assert res.status_code == 500
    assert "s3cret-operator-token" not in res.get_data(as_text=True)
    assert "apex3_auth" not in (res.headers.get("Set-Cookie") or "")
    assert client.get("/api/status", environ_overrides=EXTERNAL).status_code == 401


def test_real_order_test_endpoint_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("APEX3_ALLOW_TEST_ORDER", raising=False)
    client, broker = _dashboard(monkeypatch, "s3cret-operator-token")
    r = client.post(
        "/api/test_order", json={"symbol": "RELIANCE", "quantity": 5000, "price": 99999, "product": "MIS"},
        headers={"X-Operator-Token": "s3cret-operator-token", "Origin": "http://localhost"},
        environ_overrides=EXTERNAL,
    )
    assert r.status_code == 403
    assert not broker.execution_broker._kite.place_order.called
