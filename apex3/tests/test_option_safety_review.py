from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from apex3.broker.hybrid_adapter import HybridBrokerAdapter
from apex3.broker.rate_limiter import RateLimiter
from apex3.config import AppConfig
from apex3.strategy.engine import StrategyEngine


def test_separate_quotas_and_no_burst():
    limits = AppConfig().rate_limits
    kite = RateLimiter.for_broker(limits)
    angel = RateLimiter.for_broker(limits, angel=True)
    assert angel.get_rates()["historical"] <= 5000 / 3600
    for limiter in [kite, angel]:
        assert limiter.acquire("quotes", timeout=0.01)
        assert not limiter.acquire("quotes", timeout=0.01)


def test_lot_mismatch_blocks_contract():
    data, execution = MagicMock(), MagicMock()
    contract = dict(expiry_date="2026-12-29", strike=3000, option_type="PE", angel_token="1")
    data.get_nfo_option_contracts.return_value = [SimpleNamespace(**contract, lot_size=225)]
    execution.get_nfo_option_contracts.return_value = [SimpleNamespace(**contract, lot_size=250)]
    assert HybridBrokerAdapter(data, execution).get_nfo_option_contracts("TRENT") == []


def test_0950_uses_only_closed_bars():
    now = datetime(2026, 11, 16, 9, 50, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    bars = [SimpleNamespace(timestamp=now + timedelta(minutes=m), is_complete=True)
            for m in (-10, -5, 0, 5)]
    bars[0].is_complete = False
    engine = StrategyEngine(AppConfig(), MagicMock(), MagicMock())
    assert engine._filter_completed_candles(bars, now) == [bars[1]]

