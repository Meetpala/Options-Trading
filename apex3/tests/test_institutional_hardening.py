"""Tests for institutional hardening invariants across fund management, compliance, and cache safety."""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo
import pytest

from apex3.broker.angel_data_provider import AngelDataProvider
from apex3.broker.hybrid_adapter import HybridBrokerAdapter
from apex3.broker.kite_adapter import KiteAdapter
from apex3.config import AppConfig, LimitsConfig, OptionsConfig, RiskConfig, load_config
from apex3.models import (
    Candle,
    Decision,
    InstrumentInfo,
    MarginInfo,
    OrderMarginEstimate,
    OrderRequest,
    OrderState,
    OrderStatus,
    OrderType,
    Product,
    Quote,
    Side,
)
from apex3.reconciliation.state_machine import ManagedPosition, PositionPhase, StateMachine
from apex3.strategy.engine import StrategyEngine
from apex3.strategy.risk import cash_equity_base, compute_dynamic_max_slots, evaluate_portfolio_risk
from apex3.strategy.sizer import size_position

IST = ZoneInfo("Asia/Kolkata")


def test_kite_margins_excludes_non_cash_collateral():
    """Reconstructing true free cash must never over-count pledged non-cash collateral."""
    adapter = KiteAdapter(api_key="k", access_token="t", live_enabled=False)
    adapter._kite = MagicMock()
    # Zerodha reports net = cash + collateral - debits = 15,000 + 50,000 = 65,000
    adapter._kite.margins.return_value = {
        "net": 65000.0,
        "available": {
            "cash": 15000.0,
            "collateral": 50000.0,
            "intraday_payin": 0.0,
        },
        "utilised": {"debits": 0.0},
    }

    margin = adapter.get_margins("equity")
    assert margin.equity_available == 15000.0
    assert margin.collateral == 50000.0
    assert margin.net_value == 15000.0
    assert cash_equity_base(margin) == 15000.0

    # Even if MarginInfo is manually constructed with collateral-inflated net_value,
    # cash_equity_base, risk manager, and sizer strip collateral out.
    inflated = MarginInfo(equity_available=15000.0, equity_used=0.0, collateral=50000.0, net_value=65000.0)
    assert cash_equity_base(inflated) == 15000.0

    risk_res = evaluate_portfolio_risk(
        open_positions=[],
        margin_info=inflated,
        proposed_trade_risk_rupees=115.0,
        limits_config=LimitsConfig(max_symbols=2),
        risk_config=RiskConfig(risk_per_trade_pct=0.80, max_combined_open_risk_pct=1.60, daily_loss_limit_pct=1.60),
    )
    assert risk_res.equity_base == 15000.0
    assert risk_res.can_open_new_trade is True

    # 130 INR risk exceeds 0.80% of 15,000 (120 INR), must NOT be allowed by 65,000 collateral!
    risk_over = evaluate_portfolio_risk(
        open_positions=[],
        margin_info=inflated,
        proposed_trade_risk_rupees=130.0,
        limits_config=LimitsConfig(max_symbols=2),
        risk_config=RiskConfig(risk_per_trade_pct=0.80, max_combined_open_risk_pct=1.60, daily_loss_limit_pct=1.60),
    )
    assert risk_over.can_open_new_trade is False


def test_minimum_capital_floor_halts_new_entries(tmp_path):
    """Engine must emit HALT (MIN_CAPITAL_FLOOR_BREACHED) when live cash equity drops below floor."""
    cfg = load_config()
    cfg.options = OptionsConfig(enabled=False)
    mock_broker = MagicMock()
    mock_broker.is_session_valid.return_value = True
    mock_broker.get_orders.return_value = []
    mock_broker.get_trades.return_value = []
    mock_broker.get_positions.return_value = []
    # Below 10,000 floor
    mock_broker.get_margins.return_value = MarginInfo(equity_available=8500.0, net_value=8500.0)

    engine = StrategyEngine(cfg, mock_broker, MagicMock())
    now = datetime(2026, 3, 20, 10, 0, tzinfo=IST)
    decisions = engine.evaluate_step(now)

    assert any(d.decision == Decision.HALT and "MIN_CAPITAL_FLOOR_BREACHED" in d.reason_codes for d in decisions)
    assert mock_broker.place_order.call_count == 0


def test_dynamic_slot_scaling_and_sequential_reentry_reset():
    """Verify dynamic slot scaling with equity and clean ManagedPosition reset on sequential re-entry."""
    limits = LimitsConfig(
        max_symbols=2,
        min_capital_floor=10000.0,
        equity_per_slot_inr=7500.0,
        dynamic_slot_scaling=True,
        max_slots_ceiling=4,
    )
    assert compute_dynamic_max_slots(9500.0, limits) == 0    # Below floor
    assert compute_dynamic_max_slots(12000.0, limits) == 1   # Scaled down to 1 slot
    assert compute_dynamic_max_slots(15000.0, limits) == 2   # Standard 2 slots
    assert compute_dynamic_max_slots(30000.0, limits) == 4   # Scaled up to ceiling

    # Options dynamic slot scaling
    opt_cfg = OptionsConfig(enabled=True, min_capital_floor_inr=25000.0, capital_per_slot_inr=35000.0)
    assert compute_dynamic_max_slots(20000.0, limits, is_options_mode=True, options_config=opt_cfg) == 0
    assert compute_dynamic_max_slots(50000.0, limits, is_options_mode=True, options_config=opt_cfg) == 1
    assert compute_dynamic_max_slots(80000.0, limits, is_options_mode=True, options_config=opt_cfg) == 2

    # Sequential re-entry resets stale CLOSED position metadata cleanly
    sm = StateMachine("APEX3")
    pos = sm.get_or_create_position("RELIANCE")
    pos.phase = PositionPhase.CLOSED
    pos.protective_order_id = "OLD_SL"
    pos.exit_order_id = "OLD_EXT"
    pos.fee_lock_applied = True
    pos.stop_modification_count = 5
    pos.spot_current_stop = 2500.0

    re_pos = sm.get_or_create_position("RELIANCE")
    assert re_pos.phase == PositionPhase.FLAT
    assert re_pos.protective_order_id == ""
    assert re_pos.exit_order_id == ""
    assert re_pos.fee_lock_applied is False
    assert re_pos.stop_modification_count == 0
    assert re_pos.spot_current_stop == 0.0


def test_compliance_blocks_raw_market_and_slm_orders():
    """Both KiteAdapter and HybridBrokerAdapter must block raw MARKET and SL-M orders."""
    kite = KiteAdapter(api_key="k", access_token="t", live_enabled=True)
    kite._kite = MagicMock()
    data_prov = MagicMock()
    hybrid = HybridBrokerAdapter(data_provider=data_prov, execution_broker=kite)

    for bad_type in (OrderType.MARKET, OrderType.SL_M):
        req = OrderRequest(
            symbol="RELIANCE",
            exchange="NSE",
            side=Side.BUY,
            quantity=5,
            product=Product.MIS,
            order_type=bad_type,
        )
        with pytest.raises(ValueError, match="prohibited"):
            kite.place_order(req)
        with pytest.raises(ValueError, match="prohibited"):
            hybrid.place_order(req)

    with pytest.raises(ValueError, match="prohibited"):
        kite.modify_order("ORD1", order_type="MARKET")
    with pytest.raises(ValueError, match="prohibited"):
        hybrid.modify_order("ORD1", order_type="SL-M")


def test_candle_cache_fails_closed_across_five_min_boundary_on_error():
    """Crossing a 5-minute candle boundary must never serve stale prior-bucket candles on API error."""
    provider = AngelDataProvider(api_key="", client_code="", pin="", totp_secret="")
    provider._smart_api = MagicMock()

    mock_ok = {
        "status": True,
        "data": [
            ["2026-03-20T09:40:00+05:30", 2500.0, 2510.0, 2495.0, 2505.0, 10000],
            ["2026-03-20T09:45:00+05:30", 2505.0, 2515.0, 2500.0, 2510.0, 12000],
        ],
    }
    provider._smart_api.getCandleData.side_effect = [mock_ok, RuntimeError("429 Too Many Requests")]

    dt_1 = datetime(2026, 3, 20, 9, 49, 50, tzinfo=IST)
    with patch("apex3.broker.angel_data_provider.datetime") as mock_dt:
        mock_dt.now.return_value = dt_1
        mock_dt.fromisoformat = datetime.fromisoformat
        c1 = provider.get_historical("RELIANCE", "5minute", from_dt=dt_1 - timedelta(hours=1), to_dt=dt_1)
        assert len(c1) == 2

        # Cross 09:50 boundary and hit API error -> MUST fail closed with [], NOT stale 09:49 bucket!
        dt_2 = datetime(2026, 3, 20, 9, 50, 5, tzinfo=IST)
        mock_dt.now.return_value = dt_2
        c2 = provider.get_historical("RELIANCE", "5minute", from_dt=dt_2 - timedelta(hours=1), to_dt=dt_2)
        assert c2 == []

        # Backoff hit in the same new bucket -> still fails closed with []!
        dt_3 = datetime(2026, 3, 20, 9, 50, 8, tzinfo=IST)
        mock_dt.now.return_value = dt_3
        c3 = provider.get_historical("RELIANCE", "5minute", from_dt=dt_3 - timedelta(hours=1), to_dt=dt_3)
        assert c3 == []


def test_equity_fee_lock_respects_modification_headroom():
    """Fee-lock stop modification must not execute when broker modification headroom is exhausted."""
    cfg = load_config()
    cfg.options = OptionsConfig(enabled=False)
    mock_broker = MagicMock()
    mock_broker.is_session_valid.return_value = True
    mock_broker.get_margins.return_value = MarginInfo(equity_available=15000.0, net_value=15000.0)
    mock_broker.get_orders.return_value = []
    mock_broker.get_trades.return_value = []
    mock_broker.get_positions.return_value = []
    mock_broker.get_instrument_info.return_value = InstrumentInfo(symbol="TRENT", exchange="NSE", tick_size=0.05, lot_size=1)

    now = datetime(2026, 3, 20, 11, 30, tzinfo=IST)
    # 1.70R unrealized profit would trigger fee lock (1.60R), except headroom is exhausted
    mock_broker.get_quote.return_value = Quote(
        symbol="TRENT", exchange="NSE", last_price=1017.0, bid=1016.9, ask=1017.1, volume=5000, timestamp=now, is_fresh=True
    )
    mock_broker.get_order_status.return_value = OrderState(
        order_id="SL_1",
        status=OrderStatus.TRIGGER_PENDING,
        pending_quantity=5,
        filled_quantity=0,
    )

    engine = StrategyEngine(cfg, mock_broker, MagicMock())
    pos = engine.state_machine.get_or_create_position("TRENT")
    pos.phase = PositionPhase.OPEN_PROTECTED
    pos.side = Side.BUY
    pos.quantity = 5
    pos.average_entry = 1000.0
    pos.initial_stop_price = 990.0
    pos.current_stop_price = 990.0
    pos.target_price = 1020.0
    pos.r_value = 10.0
    pos.protective_order_id = "SL_1"
    pos.stop_modification_count = cfg.stops.max_modifications_per_order - cfg.stops.modification_headroom

    engine.evaluate_step(now)
    mock_broker.modify_order.assert_not_called()


def test_fd_benchmark_core_governance_rule_present():
    """Verify 1-year FD benchmark governance rule is encoded in config and core engine."""
    from apex3.strategy.engine import FD_BENCHMARK_ANNUAL_PCT, REQUIRE_BEAT_1Y_FD_BEFORE_CORE_LOGIC_CHANGE

    cfg = load_config()
    assert cfg.fd_benchmark_annual_pct == 7.0
    assert cfg.require_beat_1y_fd_for_logic_change is True
    assert FD_BENCHMARK_ANNUAL_PCT == 7.0
    assert REQUIRE_BEAT_1Y_FD_BEFORE_CORE_LOGIC_CHANGE is True

