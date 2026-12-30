"""APEX-3 Deterministic Strategy Engine.

Executes the 12-step deterministic decision pipeline:
 1. Session and compliance checks
 2. Connectivity, clock sync, and quote freshness
 3. Account reconciliation (pauses on foreign/manual positions)
 4. Broad-market regime filter (NIFTY 50 EMA-20 slope + ADX >= 22)
 5. Universe / Watchlist validation (max 3 symbols, MIS available)
 6. Opening range construction (09:15 - 09:30 IST)
 7. Stock signal generation (mirror rules for Long/Short, 8 gates)
 8. Position sizing and equal allocation across qualifying candidates
 9. Bounded entry execution (LIMIT order, verified broker fills)
10. Immediate protective stop placement for actual filled quantity
11. Position management: Monotonic trailing stop (+1R, ATR/structure)
12. End-of-day square-off: cutoff at 14:15, flatten at 14:55, verify flat by 14:58

CRITICAL: Fail-closed architecture. All decisions return one of:
WAIT, PROPOSED_LONG, PROPOSED_SHORT, MANAGE, EXIT, HALT.
"""
from __future__ import annotations

import logging
import threading
import time as time_mod
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from apex3.broker.interface import BrokerInterface
from apex3.config import AppConfig
from apex3.indicators.atr import compute_atr
from apex3.journal.sqlite_journal import Journal
from apex3.journal.trade_logger import TradeLogger
from apex3.models import (
    Candle,
    Decision,
    GateResult,
    GateStatus,
    InstrumentInfo,
    MarginInfo,
    OpeningRange,
    OrderRequest,
    OrderStatus,
    OrderType,
    PositionState,
    Product,
    Quote,
    Side,
    StrategyDecision,
    make_broker_tag,
)
from apex3.reconciliation.reconciler import Reconciler
from apex3.reconciliation.state_machine import PositionPhase, StateMachine
from apex3.strategy.accounting import build_session_pnl
from apex3.strategy.regime import MarketRegime, evaluate_market_regime
from apex3.strategy.risk import (
    cash_equity_base,
    compute_dynamic_max_slots,
    evaluate_portfolio_risk,
    verified_option_stop_price,
)
from apex3.strategy.schedule import SessionScheduler, SessionState
from apex3.strategy.signal import build_opening_range, evaluate_signal, validate_late_start_signal
from apex3.strategy.sizer import size_position
from apex3.strategy.trail import (
    calculate_initial_stop,
    calculate_stop_limit_prices,
    calculate_target_price,
    ceil_to_tick,
    evaluate_trailing_stop,
    floor_to_tick,
    round_to_tick,
)

IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger("apex3.engine")

# Permanent Core Strategy Governance Rule:
# Core trading logic (entry gates, regime filter, structural stop/target math) MUST NOT
# be changed unless the 1-year conservative backtest strictly beats the 1-year FD rate.
FD_BENCHMARK_ANNUAL_PCT: float = 7.0
REQUIRE_BEAT_1Y_FD_BEFORE_CORE_LOGIC_CHANGE: bool = True


def build_active_radar(cfg: dict) -> list[str]:
    """
    Merges Core Watchlist + Extended Radar + Custom User Radar into a deduplicated list.
    """
    radar_cfg = cfg.get("radar", {})
    symbols = list(radar_cfg.get("core_watchlist", []))
    if radar_cfg.get("enable_extended_radar", True):
        symbols.extend(radar_cfg.get("extended_radar", []))
    symbols.extend(radar_cfg.get("custom_user_radar", []))

    # Fallback to watchlist if radar is empty
    if not symbols:
        wl = cfg.get("watchlist", {})
        symbols = list(wl.get("symbols", [])) or list(wl.get("scanner_universe", []))

    # Deduplicate while preserving order
    seen = set()
    active_radar = []
    for sym in symbols:
        clean_sym = sym.strip().upper()
        if clean_sym and clean_sym not in seen:
            seen.add(clean_sym)
            active_radar.append(clean_sym)
    return active_radar


class StrategyEngine:
    """The central deterministic trading system for APEX-3."""

    def __init__(
        self,
        config: AppConfig,
        broker: BrokerInterface,
        journal: Journal,
        session_tag: str = "APEX3",
        trade_logger: Optional[TradeLogger] = None,
    ):
        self.config = config
        self.broker = broker
        self.journal = journal
        self.session_tag = session_tag
        self.trade_logger = trade_logger or TradeLogger(log_path="info.log", start_date="2026-10-28")

        self.scheduler = SessionScheduler(config.schedule)
        self.state_machine = StateMachine(session_tag_prefix=session_tag)
        self.reconciler = Reconciler(broker, self.state_machine, journal, session_tag, config=self.config)

        self.is_halted = False
        self.halt_reason = ""
        self.is_paused = False
        self.pause_reason = ""
        self._daily_loss_halt_date: Optional[date] = None
        self._consecutive_pnl_failures: int = 0
        self._current_session_date: Optional[date] = None
        self._flatten_completed: bool = False
        self._last_entry_bar_timestamp: Optional[datetime] = None
        self._execution_lock = threading.RLock()
        self._startup_backfill_date: Optional[date] = None
        self.last_decisions: list[StrategyDecision] = []

        # Opening ranges cache: symbol -> OpeningRange
        self.opening_ranges: dict[str, OpeningRange] = {}
        self.latest_regime_eval: Optional[Any] = None
        self.latest_session_pnl: Optional[Any] = None
        self._late_start_catchup_done: set[str] = set()
        # Exit-order supervision: when each resting exit order was first seen unfilled, and
        # per-symbol rejected-exit retry bookkeeping (count, time of last attempt).
        self._exit_first_seen: dict[str, datetime] = {}
        self._exit_retry_state: dict[str, tuple[int, datetime]] = {}
        self._sl_confirm_misses: dict[str, int] = {}

    def _quote_for_position(self, pos) -> Optional[Quote]:
        """Quote the instrument a position is actually held in (NFO option vs NSE cash)."""
        exch = getattr(pos, "exchange", "NSE") or "NSE"
        try:
            return self.broker.get_quote(pos.symbol, exchange=exch)
        except TypeError:
            return self.broker.get_quote(pos.symbol)

    def _exit_reprice_after_sec(self, pos) -> float:
        """Seconds an exit LIMIT may rest unfilled before it is cancelled and re-priced off a fresh quote."""
        return 5.0 if str(getattr(pos, "exchange", "NSE")).upper() == "NFO" else 10.0

    def _ensure_ist(self, dt: datetime) -> datetime:
        """Normalize any naive or aware datetime to Asia/Kolkata (IST)."""
        if dt.tzinfo is None:
            return dt.replace(tzinfo=IST)
        return dt.astimezone(IST)

    def _filter_completed_candles(self, candles: list[Candle], now: datetime) -> list[Candle]:
        """Return only completed candles whose bar close timestamp is <= now."""
        now_ist = self._ensure_ist(now)
        res = []
        for c in candles:
            if not getattr(c, "is_complete", True):
                continue
            ts = self._ensure_ist(c.timestamp)
            if ts + timedelta(minutes=5) <= now_ist:
                res.append(c)
        return res


    def _confirm_order_terminal(self, order_id: str, timeout_sec: float = 3.0) -> Optional[OrderState]:
        """Poll broker until order reaches a terminal state (CANCELLED, REJECTED, COMPLETE)."""
        import time as time_mod
        start_t = time_mod.time()
        last_state = None
        while time_mod.time() - start_t < timeout_sec:
            st = self.broker.get_order_status(order_id)
            if st:
                last_state = st
                if st.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.COMPLETE):
                    return st
            time_mod.sleep(0.05)
        return last_state

    def _confirm_protective_sl(self, sl_order_id: str, expected_qty: int, timeout_sec: float = 2.0) -> bool:
        """Poll broker for newly placed SL order while in transitional PENDING states until TRIGGER_PENDING."""
        import time as time_mod
        start_t = time_mod.time()
        while time_mod.time() - start_t < timeout_sec:
            sl_state = self.broker.get_order_status(sl_order_id)
            if sl_state:
                sl_qty = (
                    getattr(sl_state, "quantity", None)
                    or getattr(getattr(sl_state, "request", None), "quantity", 0)
                    or getattr(sl_state, "pending_quantity", 0)
                )
                if sl_state.status == OrderStatus.TRIGGER_PENDING and sl_qty == expected_qty:
                    return True
                if sl_state.status not in (OrderStatus.PENDING, None):
                    break
            time_mod.sleep(0.05)
        return False

    def _is_options_mode(self) -> bool:
        """Return True when NSE F&O (NFO) Directional Option Buying execution is enabled."""
        return bool(getattr(getattr(self.config, "options", None), "enabled", False))

    def _create_exit_order_request(
        self,
        symbol: str,
        side: Side,
        quantity: int,
        tag: str,
        current_price: float = 0.0,
        exchange: str = "NSE",
        product: Product = Product.MIS,
    ) -> OrderRequest:
        """Create an exchange-compliant, bounded marketable limit exit order request.

        Under NSE Retail Algo guidelines, algorithmic market orders are prohibited.
        All exits must be bounded limit orders priced using fresh quotes (best bid for SELL,
        best ask for BUY) and constrained within circuit limits and configured slippage caps.
        """
        try:
            inst = self.broker.get_instrument_info(symbol, exchange=exchange)
        except TypeError:
            inst = self.broker.get_instrument_info(symbol)
        tick = float(inst.tick_size) if inst and isinstance(getattr(inst, "tick_size", None), (int, float)) and inst.tick_size > 0 else 0.05

        # Enforce buffer (wider for NFO options due to option spreads)
        is_nfo = str(exchange).upper() == "NFO"
        if is_nfo:
            opt_cfg = getattr(self.config, "options", None) if self.config else None
            buffer_pct = float(getattr(opt_cfg, "exit_limit_buffer_pct", 1.00)) / 100.0
        else:
            max_slip = getattr(getattr(self.config, "entry", None), "max_slippage_pct", 0.15) if self.config else 0.15
            cfg_buf = getattr(getattr(self.config, "entry", None), "marketable_limit_buffer_pct", 0.15) if self.config else 0.15
            buffer_pct = min(cfg_buf, max_slip) / 100.0

        # Query fresh executable quote (best bid for SELL, best ask for BUY)
        px = 0.0
        stale_px = 0.0
        now_ts = datetime.now(IST)
        for _ in range(3):
            try:
                try:
                    q = self.broker.get_quote(symbol, exchange=exchange)
                except TypeError:
                    q = self.broker.get_quote(symbol)
                is_fresh = getattr(q, "is_fresh", True)
                q_ts = getattr(q, "timestamp", None)
                # Remember the last market price even if the quote fails the freshness test: after a
                # stop-out it is far closer to where the exit can fill than the entry price is.
                for _attr in (("bid", "last_price") if side == Side.SELL else ("ask", "last_price")):
                    _v = getattr(q, _attr, None)
                    if isinstance(_v, (int, float)) and not isinstance(_v, bool) and _v > 0:
                        stale_px = float(_v)
                        break
                age_sec = (now_ts - q_ts).total_seconds() if q_ts else 0.0
                if q and isinstance(getattr(q, "last_price", None), (int, float)) and q.last_price > 0 and is_fresh and age_sec <= 15.0:
                    if side == Side.SELL and isinstance(getattr(q, "bid", None), (int, float)) and q.bid > 0:
                        px = float(q.bid)
                    elif side == Side.BUY and isinstance(getattr(q, "ask", None), (int, float)) and q.ask > 0:
                        px = float(q.ask)
                    else:
                        px = float(q.last_price)
                    if px > 0.0:
                        break
            except Exception:
                pass
            time_mod.sleep(0.05)

        # Only where the caller supplied a fallback (previously the entry price) -- with no fallback we still fail closed.
        if px <= 0.0 and stale_px > 0.0 and isinstance(current_price, (int, float)) and current_price > 0:
            px = stale_px
            if is_nfo:
                # Unverified price: use the escalated buffer so the order is still marketable.
                buffer_pct = max(buffer_pct, float(getattr(opt_cfg, "exit_escalate_buffer_pct", 2.50)) / 100.0)
            logger.warning("Exit order for %s priced off a non-fresh quote (%.2f); will be re-priced if it rests", symbol, px)

        if px <= 0.0 and isinstance(current_price, (int, float)) and current_price > 0:
            px = float(current_price)

        if px <= 0.0:
            err_msg = f"Cannot construct exit order for {symbol}: valid price quote is required (got {px})"
            logger.critical(err_msg)
            raise ValueError(err_msg)

        lower_c = float(inst.lower_circuit) if inst and isinstance(getattr(inst, "lower_circuit", None), (int, float)) and inst.lower_circuit > 0 else 0.0
        upper_c = float(inst.upper_circuit) if inst and isinstance(getattr(inst, "upper_circuit", None), (int, float)) and inst.upper_circuit > 0 else 0.0

        if side == Side.SELL:
            raw_limit = max(tick, px * (1.0 - buffer_pct))
            if lower_c > 0:
                raw_limit = max(raw_limit, lower_c)
            limit_px = max(tick, floor_to_tick(raw_limit, tick))
        else:
            raw_limit = px * (1.0 + buffer_pct)
            if upper_c > 0:
                raw_limit = min(raw_limit, upper_c)
            limit_px = ceil_to_tick(raw_limit, tick)

        return OrderRequest(
            symbol=symbol,
            exchange=exchange,
            side=side,
            quantity=quantity,
            product=product,
            order_type=OrderType.LIMIT,
            price=limit_px,
            tag=tag,
            strategy_id=self.session_tag,
        )

    def _reconcile_entering_option(self, ent_pos, entry_state, now: datetime) -> None:
        """Reconcile a pending NFO option BUY entry (optimistic reprice + catastrophic SL on fill)."""
        from apex3.strategy.options_resolver import (
            OptionContractSpec,
            compute_catastrophic_option_sl,
            estimate_option_stop_risk,
        )
        opt_cfg = self.config.options
        tick = 0.05
        try:
            inst = self.broker.get_instrument_info(ent_pos.symbol, exchange=ent_pos.exchange)
            if inst and getattr(inst, "tick_size", 0.0) > 0:
                tick = float(inst.tick_size)
        except Exception:
            inst = None

        if entry_state.status == OrderStatus.COMPLETE or entry_state.filled_quantity > 0:
            current_fill_qty = int(getattr(entry_state, "filled_quantity", 0) or 0)
            if current_fill_qty <= 0:
                if entry_state.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                    ent_pos.phase = PositionPhase.FLAT
                    ent_pos.quantity = 0
                return

            if entry_state.status not in (OrderStatus.COMPLETE, OrderStatus.CANCELLED, OrderStatus.REJECTED):
                try:
                    self.broker.cancel_order(ent_pos.entry_order_id)
                except Exception as cancel_err:
                    logger.warning("Failed to cancel remaining option entry for %s: %s", ent_pos.symbol, cancel_err)
                term_state = self._confirm_order_terminal(ent_pos.entry_order_id, timeout_sec=0.5)
                if term_state:
                    entry_state = term_state

            confirmed_qty = int(getattr(entry_state, "filled_quantity", 0) or current_fill_qty or 0)
            if confirmed_qty <= 0:
                ent_pos.phase = PositionPhase.FLAT
                ent_pos.quantity = 0
                return

            ent_pos.quantity = confirmed_qty
            if entry_state.average_price > 0:
                ent_pos.average_entry = float(entry_state.average_price)
            ent_pos.best_favorable_price = ent_pos.average_entry

            # Place catastrophic broker-resting option SL (-35% safety net against VM/internet drop)
            lower_c = float(inst.lower_circuit) if inst and getattr(inst, "lower_circuit", 0.0) > 0 else 0.0
            cat_trig, cat_lim = compute_catastrophic_option_sl(
                entry_premium=ent_pos.average_entry,
                tick_size=tick,
                opt_cfg=opt_cfg,
                lower_circuit=lower_c,
            )
            ent_pos.catastrophic_sl_price = cat_trig
            ent_pos.pending_stop_limit_price = cat_lim
            ent_pos.initial_stop_price = cat_trig
            ent_pos.current_stop_price = cat_trig

            sl_confirmed = False
            if not ent_pos.protective_order_id:
                sl_req = OrderRequest(
                    symbol=ent_pos.symbol,
                    exchange=ent_pos.exchange,
                    side=Side.SELL,
                    quantity=confirmed_qty,
                    product=ent_pos.product,
                    order_type=OrderType.SL,
                    price=cat_lim,
                    trigger_price=cat_trig,
                    tag=make_broker_tag(self.session_tag, ent_pos.underlying_symbol or ent_pos.symbol, "OSL"),
                    strategy_id=self.session_tag,
                )
                try:
                    sl_order_id = self.broker.place_order(sl_req)
                    if not sl_order_id:
                        raise ValueError("missing protective stop ID")
                    ent_pos.protective_order_id = sl_order_id
                    sl_confirmed = self._confirm_protective_sl(sl_order_id, confirmed_qty, timeout_sec=2.0)
                except Exception as sl_err:
                    logger.error("Cannot verify option SL for %s: %s", ent_pos.symbol, sl_err)
                    if not ent_pos.protective_order_id:
                        # A lost response can leave a live SELL on the exchange.
                        # Another SELL could turn this long option into a naked short.
                        self.is_paused = True
                        self.pause_reason = "OPTION_SL_ACK_UNKNOWN"
                        ent_pos.phase = PositionPhase.ERROR
                        self.journal.log_warning(
                            severity="CRITICAL", code=self.pause_reason,
                            message=f"{ent_pos.symbol} may be unprotected. Check orders and position immediately.",
                        )
                        return
            else:
                sl_confirmed = self._confirm_protective_sl(ent_pos.protective_order_id, confirmed_qty, timeout_sec=2.0)

            if sl_confirmed:
                self._sl_confirm_misses.pop(ent_pos.symbol, None)
                ent_pos.phase = PositionPhase.OPEN_PROTECTED
                ent_pos.entry_timestamp = ent_pos.entry_timestamp or now
                self.journal.log_event(
                    event_type="OPTION_ENTRY_FILLED_PROTECTED",
                    symbol=ent_pos.symbol,
                    side="BUY",
                    data={
                        "underlying": ent_pos.underlying_symbol,
                        "option_type": ent_pos.option_type,
                        "strike": ent_pos.strike,
                        "quantity": ent_pos.quantity,
                        "entry_premium": ent_pos.average_entry,
                        "catastrophic_sl": cat_trig,
                        "spot_stop": ent_pos.spot_current_stop,
                        "spot_target": ent_pos.spot_target_price,
                        "sl_order_id": ent_pos.protective_order_id,
                    },
                    explanation=f"Option {ent_pos.symbol} filled ({ent_pos.quantity} qty @ {ent_pos.average_entry:.2f}); catastrophic SL @ {cat_trig:.2f} confirmed",
                )
                try:
                    self.trade_logger.record_entry(
                        symbol=ent_pos.symbol,
                        side=Side.BUY,
                        quantity=ent_pos.quantity,
                        price=ent_pos.average_entry,
                        order_id=ent_pos.entry_order_id,
                        trade_id=ent_pos.entry_order_id,
                        timestamp=now,
                        initial_stop=cat_trig,
                        target_price=getattr(ent_pos, "spot_target_price", 0.0),
                        risk_rupees=abs(ent_pos.average_entry - cat_trig) * ent_pos.quantity,
                        tag=getattr(ent_pos, "strategy_tag", self.session_tag),
                    )
                except Exception as log_err:
                    logger.error("Error logging option entry to trade_logger: %s", log_err)
            else:
                self._last_entry_bar_timestamp = None
                misses = self._sl_confirm_misses.get(ent_pos.symbol, 0) + 1
                self._sl_confirm_misses[ent_pos.symbol] = misses
                if ent_pos.protective_order_id and misses < 3:
                    # The SL was accepted but is not yet TRIGGER_PENDING in the order book. Selling now
                    # would leave a live SL behind that could sell a second time. Re-check next cycle.
                    ent_pos.phase = PositionPhase.ENTERING
                    logger.warning("Catastrophic option SL %s for %s not confirmed yet (check %d/3)", ent_pos.protective_order_id, ent_pos.symbol, misses)
                    return
                if ent_pos.protective_order_id:
                    try:
                        self.broker.cancel_order(ent_pos.protective_order_id)
                    except Exception as c_err:
                        logger.warning("Error cancelling unconfirmed option SL %s: %s", ent_pos.protective_order_id, c_err)
                    sl_term = self._confirm_order_terminal(ent_pos.protective_order_id, timeout_sec=2.0)
                    if sl_term and sl_term.status == OrderStatus.COMPLETE:
                        ent_pos.phase = PositionPhase.CLOSED
                        ent_pos.quantity = 0
                        self._sl_confirm_misses.pop(ent_pos.symbol, None)
                        return
                    if verified_option_stop_price(sl_term, ent_pos.quantity) > 0:
                        # Cancel did not take and the stop is in fact live: the position is protected.
                        ent_pos.phase = PositionPhase.OPEN_PROTECTED
                        ent_pos.entry_timestamp = ent_pos.entry_timestamp or now
                        self._sl_confirm_misses.pop(ent_pos.symbol, None)
                        return
                    if not sl_term or sl_term.status not in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                        self.is_paused = True
                        self.pause_reason = "OPTION_SL_CANCEL_UNKNOWN"
                        ent_pos.phase = PositionPhase.ENTERING
                        return
                    sl_part = int(sl_term.filled_quantity or 0)
                    ent_pos.quantity = max(0, ent_pos.quantity - sl_part)
                    ent_pos.protective_order_id = ""
                    if ent_pos.quantity <= 0:
                        ent_pos.phase = PositionPhase.CLOSED
                        self._sl_confirm_misses.pop(ent_pos.symbol, None)
                        return
                self._sl_confirm_misses.pop(ent_pos.symbol, None)
                logger.critical("EMERGENCY: Catastrophic option SL unconfirmed for %s! Liquidating immediately.", ent_pos.symbol)
                try:
                    emer_exit = self._create_exit_order_request(
                        symbol=ent_pos.symbol,
                        side=Side.SELL,
                        quantity=ent_pos.quantity,
                        tag=make_broker_tag(self.session_tag, ent_pos.underlying_symbol or ent_pos.symbol, "FLT"),
                        current_price=ent_pos.average_entry,
                        exchange=ent_pos.exchange,
                        product=ent_pos.product,
                    )
                    ent_pos.exit_order_id = self.broker.place_order(emer_exit)
                    ent_pos.phase = PositionPhase.EXITING
                except Exception as em_err:
                    logger.critical("FATAL: Failed emergency option liquidation for %s: %s", ent_pos.symbol, em_err)
                    ent_pos.phase = PositionPhase.ERROR
                self.is_paused = True
                self.pause_reason = f"PROTECTIVE_STOP_FAILED_{ent_pos.symbol}"
        elif entry_state.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED):
            ent_pos.phase = PositionPhase.FLAT
            ent_pos.quantity = 0
            self._last_entry_bar_timestamp = None
        else:
            elapsed = (now - ent_pos.entry_timestamp).total_seconds() if ent_pos.entry_timestamp else 0.0
            # Optimistic inside-spread entry: reprice once toward live ask after entry_reprice_after_sec if spot still valid
            if (
                ent_pos.entry_was_optimistic
                and entry_state.status == OrderStatus.OPEN
                and not self.is_paused
                and ent_pos.entry_reprice_attempts == 0
                and elapsed >= float(opt_cfg.entry_reprice_after_sec)
            ):
                ent_pos.entry_reprice_attempts += 1
                try:
                    opt_q = self.broker.get_quote(ent_pos.symbol, exchange=ent_pos.exchange)
                    spot_q = self.broker.get_quote(ent_pos.underlying_symbol, exchange="NSE") if ent_pos.underlying_symbol else None
                    spot_ok = bool(spot_q and spot_q.is_fresh and spot_q.last_price > 0 and ent_pos.spot_initial_stop > 0)
                    if spot_q and spot_q.is_fresh and spot_q.last_price > 0 and ent_pos.spot_initial_stop > 0:
                        if ent_pos.underlying_side == Side.BUY and spot_q.last_price <= ent_pos.spot_initial_stop:
                            spot_ok = False
                        elif ent_pos.underlying_side == Side.SELL and spot_q.last_price >= ent_pos.spot_initial_stop:
                            spot_ok = False
                    if spot_ok and opt_q and opt_q.is_fresh and opt_q.bid > 0 and opt_q.ask >= opt_q.bid:
                        mid = (opt_q.bid + opt_q.ask) / 2.0
                        sprd_pct = ((opt_q.ask - opt_q.bid) / mid * 100.0) if mid > 0 else 999.0
                        if sprd_pct <= opt_cfg.max_option_spread_pct:
                            new_lim = ceil_to_tick(opt_q.ask + tick, tick=tick)
                            approved_risk = max(0.0, float(getattr(ent_pos, "approved_entry_risk_inr", 0.0) or 0.0))
                            quantity = int(getattr(ent_pos, "requested_quantity", 0) or ent_pos.quantity or 0)
                            try:
                                current_equity = cash_equity_base(self.broker.get_margins())
                            except Exception:
                                current_equity = 0.0
                            current_trade_budget = current_equity * self.config.risk.risk_per_trade_pct / 100.0
                            risk_ceiling = min(approved_risk, current_trade_budget)
                            lower_circuit = float(getattr(inst, "lower_circuit", 0.0) or 0.0) if inst else 0.0
                            risk_contract = OptionContractSpec(
                                underlying=ent_pos.underlying_symbol or ent_pos.symbol,
                                expiry_date=now.date(),
                                strike=float(getattr(ent_pos, "strike", 0.0) or 0.0),
                                option_type=getattr(ent_pos, "option_type", "CE") or "CE",
                                lot_size=max(1, int(getattr(ent_pos, "lot_size", 1) or 1)),
                                tick_size=tick,
                                zerodha_symbol=ent_pos.symbol,
                            )
                            repriced_risk = estimate_option_stop_risk(
                                entry_premium=new_lim,
                                quantity=quantity,
                                contract=risk_contract,
                                opt_cfg=opt_cfg,
                                costs=self.config.costs,
                                lower_circuit=lower_circuit,
                            )
                            if quantity > 0 and risk_ceiling > 0 and repriced_risk <= risk_ceiling:
                                self.broker.modify_order(ent_pos.entry_order_id, price=new_lim)
                                ent_pos.average_entry = new_lim
                                cat_trig, cat_lim = compute_catastrophic_option_sl(
                                    entry_premium=new_lim,
                                    tick_size=tick,
                                    opt_cfg=opt_cfg,
                                    lower_circuit=lower_circuit,
                                )
                                ent_pos.catastrophic_sl_price = cat_trig
                                ent_pos.pending_stop_limit_price = cat_lim
                                logger.info("Repriced optimistic option entry %s to live ask+1t (%.2f; estimated risk Rs %.2f)", ent_pos.symbol, new_lim, repriced_risk)
                            else:
                                logger.warning(
                                    "Skipped option entry reprice for %s: estimated risk Rs %.2f exceeds approved/current budget Rs %.2f",
                                    ent_pos.symbol,
                                    repriced_risk,
                                    risk_ceiling,
                                )
                except Exception as rep_err:
                    logger.warning("Optimistic option entry reprice failed for %s: %s", ent_pos.symbol, rep_err)

            timeout_sec = getattr(getattr(self.config, "entry", None), "unfilled_timeout_sec", 30)
            if elapsed > timeout_sec:
                try:
                    self.broker.cancel_order(ent_pos.entry_order_id)
                except Exception as ce:
                    logger.warning("Error cancelling timed-out option entry %s: %s", ent_pos.symbol, ce)
                term_ref = self._confirm_order_terminal(ent_pos.entry_order_id)
                if term_ref and term_ref.filled_quantity > 0:
                    self._reconcile_entering_option(ent_pos, term_ref, now)
                elif term_ref and term_ref.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                    ent_pos.phase = PositionPhase.FLAT
                    ent_pos.quantity = 0
                    self._last_entry_bar_timestamp = None

    def _manage_open_option_position(self, pos, now: datetime, decisions: list[StrategyDecision]) -> None:
        """Hybrid Spot-Triggered Management for an active NFO Option BUY position.

        Monitors live NSE underlying spot against:
          1. Spot Structural / Trailed / Fee-Locked Stop Loss
          2. Spot 2.0R Target Hit
          3. Monotonic Spot Trailing Stop (+1.0R activated, 1.5x ATR behind HWM/LWM) + Fee-Lock (+1.60R / 14:15)
        Upon any spot trigger, cancels the broker-resting catastrophic option SL, confirms terminal,
        and submits a bounded marketable LIMIT SELL on the NFO option contract.
        """
        opt_cfg = self.config.options
        spot_sym = pos.underlying_symbol or pos.symbol
        spot_q = self.broker.get_quote(spot_sym, exchange="NSE")
        if not spot_q or not spot_q.is_fresh or spot_q.last_price <= 0:
            logger.warning("Skipping hybrid spot management for option %s: spot quote %s stale/missing", pos.symbol, spot_sym)
            return

        spot_px = float(spot_q.last_price)
        if pos.spot_entry_price <= 0:
            pos.spot_entry_price = spot_px
        if pos.spot_best_favorable <= 0:
            pos.spot_best_favorable = spot_px

        if pos.underlying_side == Side.BUY:
            pos.spot_best_favorable = max(pos.spot_best_favorable, spot_px)
            fav_exc = pos.spot_best_favorable - pos.spot_entry_price
            curr_exc = spot_px - pos.spot_entry_price
            spot_stop_hit = pos.spot_current_stop > 0 and spot_px <= pos.spot_current_stop
            spot_target_hit = pos.spot_target_price > 0 and spot_px >= pos.spot_target_price
        else:
            pos.spot_best_favorable = min(pos.spot_best_favorable, spot_px)
            fav_exc = pos.spot_entry_price - pos.spot_best_favorable
            curr_exc = pos.spot_entry_price - spot_px
            spot_stop_hit = pos.spot_current_stop > 0 and spot_px >= pos.spot_current_stop
            spot_target_hit = pos.spot_target_price > 0 and spot_px <= pos.spot_target_price

        spot_r = pos.spot_r_value if pos.spot_r_value > 0 else max(0.05, abs(pos.spot_entry_price - pos.spot_initial_stop))
        hwm_r = fav_exc / spot_r if spot_r > 0 else 0.0
        curr_r = curr_exc / spot_r if spot_r > 0 else 0.0

        # 1. Spot Exit Triggers (Stop Loss or 2.0R Target Hit)
        if spot_stop_hit or spot_target_hit:
            if spot_stop_hit:
                if pos.trail_activated:
                    exit_reason = "SPOT_TRAILING_STOP"
                    tag_sfx = "OTR"
                elif pos.fee_lock_applied:
                    exit_reason = "SPOT_FEE_LOCK_STOP"
                    tag_sfx = "OFL"
                else:
                    exit_reason = "SPOT_STOP_LOSS"
                    tag_sfx = "OST"
            else:
                exit_reason = "SPOT_TARGET_HIT"
                tag_sfx = "OTG"

            # Cancel resting catastrophic broker SL FIRST and verify terminal to prevent double-sell
            sl_filled = 0
            if pos.protective_order_id:
                try:
                    self.broker.cancel_order(pos.protective_order_id)
                except Exception as c_err:
                    logger.warning("Error cancelling catastrophic option SL %s: %s", pos.protective_order_id, c_err)
                sl_st = self._confirm_order_terminal(pos.protective_order_id, timeout_sec=2.0)
                if sl_st and sl_st.status == OrderStatus.COMPLETE:
                    pos.phase = PositionPhase.CLOSED
                    pos.quantity = 0
                    decisions.append(
                        StrategyDecision(
                            decision=Decision.EXIT,
                            symbol=pos.symbol,
                            side=pos.side,
                            timestamp_ist=now,
                            reason_codes=["CATASTROPHIC_OPTION_SL_FILLED"],
                            explanation=f"Catastrophic option SL {pos.protective_order_id} filled during {exit_reason}",
                            broker_action="OPTION_SL_FILLED",
                        )
                    )
                    return
                if not sl_st or sl_st.status not in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                    logger.warning("Catastrophic SL %s cancel unconfirmed (%s); deferring option exit to next cycle", pos.protective_order_id, getattr(sl_st, "status", "UNKNOWN"))
                    return
                sl_filled = int(getattr(sl_st, "filled_quantity", 0) or 0)

            rem_qty = max(0, pos.quantity - sl_filled)
            if rem_qty <= 0:
                pos.phase = PositionPhase.CLOSED
                pos.quantity = 0
                return

            exit_req = self._create_exit_order_request(
                symbol=pos.symbol,
                side=Side.SELL,
                quantity=rem_qty,
                tag=make_broker_tag(self.session_tag, spot_sym, tag_sfx),
                current_price=pos.average_entry,
                exchange=pos.exchange,
                product=pos.product,
            )
            exit_order_id = self.broker.place_order(exit_req)
            pos.exit_order_id = exit_order_id
            pos.phase = PositionPhase.EXITING

            ex_st = self.broker.get_order_status(exit_order_id)
            if ex_st and ex_st.status == OrderStatus.COMPLETE:
                pos.phase = PositionPhase.CLOSED
                pos.quantity = 0
                fill_px = ex_st.average_price or pos.average_entry
                try:
                    self.trade_logger.record_exit(
                        symbol=pos.symbol,
                        side=Side.SELL,
                        quantity=ex_st.filled_quantity or rem_qty,
                        exit_price=fill_px,
                        entry_price=pos.average_entry,
                        order_id=exit_order_id,
                        trade_id=exit_order_id,
                        exit_reason=exit_reason,
                        timestamp=now,
                        entry_time=pos.entry_timestamp,
                        initial_stop=pos.catastrophic_sl_price,
                    )
                except Exception:
                    pass

            self.journal.log_event(
                event_type=exit_reason,
                symbol=pos.symbol,
                side="SELL",
                data={
                    "underlying": spot_sym,
                    "spot_price": spot_px,
                    "spot_stop": pos.spot_current_stop,
                    "spot_target": pos.spot_target_price,
                    "exit_order_id": exit_order_id,
                },
                explanation=f"{exit_reason} triggered by {spot_sym} spot @ {spot_px:.2f}; exited {rem_qty} {pos.symbol}",
            )
            decisions.append(
                StrategyDecision(
                    decision=Decision.EXIT,
                    symbol=pos.symbol,
                    side=pos.side,
                    timestamp_ist=now,
                    reason_codes=[exit_reason],
                    explanation=f"{exit_reason} on {spot_sym} @ {spot_px:.2f} -> selling {rem_qty} {pos.symbol}",
                    open_r=round(curr_r, 2),
                    best_favorable_price=pos.spot_best_favorable,
                    current_stop=pos.spot_current_stop,
                    broker_action=f"OPTION_EXIT_{exit_reason}",
                )
            )
            return

        # 2. Monotonic Spot Trailing Stop (+1.0R activated, 1.5x ATR) & Fee-Lock (+1.60R / 14:15 IST)
        broker_action = "NONE"
        reason_codes = ["OPTION_HOLDING_FOR_TARGET"]
        explanation = f"Holding {pos.symbol} (Spot {spot_sym}={spot_px:.2f}, SpotSL={pos.spot_current_stop:.2f}, SpotTgt={pos.spot_target_price:.2f}, {curr_r:+.2f}R)"

        candidate_spot_stop = pos.spot_current_stop
        stop_moved_reason = ""

        # A. Spot Trailing Stop (activates only after +1.0R — never chokes early breakouts!)
        if opt_cfg.spot_trail_enabled and hwm_r >= opt_cfg.spot_trail_activation_r and spot_r > 0:
            atr_buf = (opt_cfg.spot_trail_atr_mult * pos.spot_atr) if pos.spot_atr > 0 else (0.75 * spot_r)
            if pos.underlying_side == Side.BUY:
                floor_lock = pos.spot_entry_price + (opt_cfg.spot_trail_min_lock_r * spot_r)
                atr_trail = pos.spot_best_favorable - atr_buf
                cand = floor_to_tick(max(floor_lock, atr_trail), tick=0.05)
                if cand > candidate_spot_stop and cand < spot_px:
                    candidate_spot_stop = cand
                    stop_moved_reason = "SPOT_TRAIL_STEP"
                    pos.trail_activated = True
            else:
                ceil_lock = pos.spot_entry_price - (opt_cfg.spot_trail_min_lock_r * spot_r)
                atr_trail = pos.spot_best_favorable + atr_buf
                cand = ceil_to_tick(min(ceil_lock, atr_trail), tick=0.05)
                if (candidate_spot_stop <= 0 or cand < candidate_spot_stop) and cand > spot_px:
                    candidate_spot_stop = cand
                    stop_moved_reason = "SPOT_TRAIL_STEP"
                    pos.trail_activated = True

        # B. Fee-Lock Step (+1.60R -> +0.60R, or 14:15 IST +1.15R -> +0.35R)
        if not pos.fee_lock_applied and spot_r > 0:
            now_hhmm = now.strftime("%H:%M")
            lock_r = None
            if hwm_r >= self.config.stops.fee_lock_trigger_r:
                lock_r = self.config.stops.fee_lock_profit_r
            elif now_hhmm >= self.config.stops.late_day_protection_time and curr_r >= self.config.stops.late_day_lock_trigger_r:
                lock_r = self.config.stops.late_day_lock_profit_r
            if lock_r is not None:
                if pos.underlying_side == Side.BUY:
                    cand = ceil_to_tick(pos.spot_entry_price + lock_r * spot_r, tick=0.05)
                    if cand > candidate_spot_stop and cand < spot_px:
                        candidate_spot_stop = cand
                        stop_moved_reason = "SPOT_FEE_LOCK_STEP"
                        pos.fee_lock_applied = True
                else:
                    cand = floor_to_tick(pos.spot_entry_price - lock_r * spot_r, tick=0.05)
                    if (candidate_spot_stop <= 0 or cand < candidate_spot_stop) and cand > spot_px:
                        candidate_spot_stop = cand
                        stop_moved_reason = "SPOT_FEE_LOCK_STEP"
                        pos.fee_lock_applied = True

        if stop_moved_reason and candidate_spot_stop != pos.spot_current_stop:
            prev_s = pos.spot_current_stop
            pos.spot_current_stop = candidate_spot_stop
            broker_action = f"UPDATED_SPOT_STOP_{candidate_spot_stop:.2f}"
            reason_codes = [stop_moved_reason]
            explanation = f"Moved {spot_sym} spot stop {prev_s:.2f} -> {candidate_spot_stop:.2f} ({stop_moved_reason} at {hwm_r:.2f}R) for {pos.symbol}"
            self.journal.log_stop_change(
                symbol=pos.symbol,
                side=pos.underlying_side.value,
                previous_stop=prev_s,
                new_stop=candidate_spot_stop,
                reason=stop_moved_reason,
                r_multiple=round(hwm_r, 2),
                best_favorable_price=pos.spot_best_favorable,
                modification_number=pos.stop_modification_count,
            )

        decisions.append(
            StrategyDecision(
                decision=Decision.MANAGE,
                symbol=pos.symbol,
                side=pos.side,
                timestamp_ist=now,
                reason_codes=reason_codes,
                explanation=explanation,
                open_r=round(curr_r, 2),
                best_favorable_price=pos.spot_best_favorable,
                current_stop=pos.spot_current_stop,
                proposed_stop=pos.spot_current_stop,
                broker_action=broker_action,
            )
        )

    def _submit_option_entry(
        self,
        *,
        sym: str,
        side: Side,
        sig,
        entry_price: float,
        initial_stop: float,
        atr_val: float,
        spot_tick: float,
        session_date: date,
        now: datetime,
        margin_info: MarginInfo,
        session_pnl,
        broker_orders: list,
        broker_positions: list,
        risk_positions: list[PositionState],
        completed_stock_candles: list[Candle],
        decisions: list[StrategyDecision],
    ) -> bool:
        """Resolve liquid ATM NFO option contract, place optimistic BUY NRML order, and attach catastrophic SL."""
        from apex3.strategy.options_resolver import (
            compute_catastrophic_option_sl,
            select_liquid_option_contract,
        )
        from apex3.strategy.sizer import compute_usable_margin

        opt_cfg = self.config.options

        # 1. Options Hard Daily Loss Limit check
        if opt_cfg.daily_loss_limit_inr > 0 and session_pnl is not None:
            net_day = float(getattr(session_pnl, "net_pnl", 0.0) or 0.0)
            if net_day <= -abs(opt_cfg.daily_loss_limit_inr):
                self._daily_loss_halt_date = session_date
                self.is_paused = True
                self.pause_reason = "OPTION_DAILY_LOSS_LIMIT_BREACHED"
                decisions.append(
                    StrategyDecision(
                        decision=Decision.HALT,
                        symbol=sym,
                        side=side,
                        timestamp_ist=now,
                        reason_codes=["OPTION_DAILY_LOSS_LIMIT_BREACHED"],
                        explanation=f"Options daily net P&L (Rs {net_day:,.2f}) breached hard cap (-Rs {opt_cfg.daily_loss_limit_inr:,.2f})",
                    )
                )
                return False

        # 2. Check usable cash margin (after 5% safety reserve)
        usable_cash = compute_usable_margin(margin_info, self.config.limits.safety_reserve_pct)
        account_equity = cash_equity_base(margin_info)
        max_trade_loss = account_equity * (self.config.risk.risk_per_trade_pct / 100.0)
        if usable_cash <= 0 or max_trade_loss <= 0:
            decisions.append(
                StrategyDecision(
                    decision=Decision.WAIT,
                    symbol=sym,
                    side=side,
                    timestamp_ist=now,
                    reason_codes=[
                        "OPTION_RISK_BUDGET_UNAVAILABLE"
                        if max_trade_loss <= 0
                        else "OPTION_MARGIN_UNAVAILABLE"
                    ],
                    explanation="Option entry blocked because verified cash or the per-trade risk budget is unavailable",
                )
            )
            return False

        # 3. Live F&O Eligibility + 5-Level Market Depth ATM Strike Selection
        opt_sel = select_liquid_option_contract(
            broker=self.broker,
            underlying=sym,
            spot_side=side,
            spot_price=entry_price,
            today=session_date,
            opt_cfg=opt_cfg,
            available_margin=usable_cash,
            max_loss_per_trade_inr=max_trade_loss,
            costs=self.config.costs,
        )
        if not opt_sel.is_valid or opt_sel.contract is None:
            decisions.append(
                StrategyDecision(
                    decision=Decision.WAIT,
                    symbol=sym,
                    side=side,
                    timestamp_ist=now,
                    reason_codes=[opt_sel.reason_code or "OPTION_LIQUIDITY_REJECTED"],
                    explanation=opt_sel.explanation,
                    gates=sig.gates,
                )
            )
            return False

        option_risk_status = evaluate_portfolio_risk(
            open_positions=risk_positions,
            margin_info=margin_info,
            proposed_trade_risk_rupees=opt_sel.estimated_stop_risk_inr,
            limits_config=self.config.limits,
            risk_config=self.config.risk,
            additional_realized_pnl=float(getattr(session_pnl, "realized_pnl", 0.0) or 0.0),
            estimated_charges=float(getattr(session_pnl, "estimated_charges", 0.0) or 0.0),
            is_options_mode=True,
            options_config=opt_cfg,
            costs=self.config.costs,
        )
        if not option_risk_status.can_open_new_trade:
            decisions.append(
                StrategyDecision(
                    decision=Decision.WAIT,
                    symbol=sym,
                    side=side,
                    timestamp_ist=now,
                    reason_codes=["PORTFOLIO_RISK_LIMIT_BREACHED"],
                    explanation=f"Option portfolio risk check rejected entry: {option_risk_status.gate.reason}",
                    gates=[option_risk_status.gate],
                )
            )
            return False

        contract = opt_sel.contract
        opt_sym = contract.zerodha_symbol
        opt_exch = opt_cfg.exchange
        opt_prod = Product.NRML if opt_cfg.product == "NRML" else Product.MIS
        opt_qty = opt_sel.quantity
        opt_limit_px = opt_sel.entry_limit_price
        planned_cat_trig, planned_cat_lim = compute_catastrophic_option_sl(
            entry_premium=opt_limit_px,
            tick_size=contract.tick_size,
            opt_cfg=opt_cfg,
        )

        # 4. Duplicate order / existing position idempotency guard on option contract
        tag = make_broker_tag(self.session_tag, sym, f"O{now.strftime('%H%M')}")
        dup_orders = [
            o for o in broker_orders
            if getattr(o, "request", None)
            and o.request.symbol == opt_sym
            and o.status in (OrderStatus.OPEN, OrderStatus.TRIGGER_PENDING, OrderStatus.PENDING)
        ]
        dup_positions = [
            p for p in broker_positions
            if p.symbol == opt_sym and abs(p.quantity) > 0
        ]
        if dup_orders or dup_positions:
            decisions.append(
                StrategyDecision(
                    decision=Decision.WAIT,
                    symbol=opt_sym,
                    side=Side.BUY,
                    timestamp_ist=now,
                    reason_codes=["DUPLICATE_OPTION_ORDER_PREVENTED"],
                    explanation=f"Skipped duplicate option entry for {opt_sym}: active order or position already exists",
                )
            )
            return False

        # 5. Compute underlying Spot Target (2.0R) and Spot R
        spot_target = calculate_target_price(
            side=side,
            entry_price=entry_price,
            initial_stop=initial_stop,
            target_r=self.config.stops.target_r,
            tick_size=spot_tick,
        )
        spot_r = abs(entry_price - initial_stop)

        # 6. Pre-check broker order margin & place Option BUY Order (BOTH Bull CE and Bear PE are Side.BUY!)
        entry_req = OrderRequest(
            symbol=opt_sym,
            exchange=opt_exch,
            side=Side.BUY,
            quantity=opt_qty,
            product=opt_prod,
            order_type=OrderType.LIMIT,
            price=opt_limit_px,
            tag=tag,
            strategy_id=self.session_tag,
        )

        try:
            estimate = self.broker.estimate_order_margin(entry_req)
            required = float(estimate.required_margin)
            total = max(required + float(estimate.charges), float(estimate.total), opt_qty * opt_limit_px)
            if not (0 < required <= total <= usable_cash):
                raise ValueError("invalid or unaffordable margin")
        except Exception:
            decisions.append(StrategyDecision(
                decision=Decision.WAIT, symbol=opt_sym, side=Side.BUY, timestamp_ist=now,
                reason_codes=["OPTION_MARGIN_UNVERIFIED"],
                explanation="Broker margin including charges is unavailable or exceeds usable cash.",
            ))
            return False

        try:
            entry_order_id = self.broker.place_order(entry_req)
            if not entry_order_id:
                raise ValueError("missing order ID")
        except Exception:
            # The exchange may have accepted an order despite a lost acknowledgement.
            self.is_paused = True
            self.pause_reason = "OPTION_ENTRY_ACK_UNKNOWN"
            decisions.append(StrategyDecision(
                decision=Decision.HALT, symbol=opt_sym, side=Side.BUY, timestamp_ist=now,
                reason_codes=[self.pause_reason],
                explanation="Reconcile broker orders and fills before resuming. No automatic retry.",
            ))
            return False
        try:
            entry_state = self.broker.get_order_status(entry_order_id)
        except Exception:
            entry_state = None  # Retain the ID as ENTERING and reconcile on the next cycle.
        if (entry_state and not entry_state.filled_quantity
                and entry_state.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED)):
            self._last_entry_bar_timestamp = None
            rej_msg = getattr(entry_state, "status_message", "Order rejected")
            self.journal.log_warning(
                severity="ERROR",
                code="OPTION_ENTRY_REJECTED",
                message=f"Option entry {entry_order_id} for {opt_sym} was {entry_state.status.value}: {rej_msg}",
            )
            decisions.append(
                StrategyDecision(
                    decision=Decision.WAIT,
                    symbol=opt_sym,
                    side=Side.BUY,
                    timestamp_ist=now,
                    reason_codes=["OPTION_ENTRY_REJECTED"],
                    explanation=f"Option order {entry_order_id} {entry_state.status.value}: {rej_msg}",
                )
            )
            return False

        managed = self.state_machine.get_or_create_position(opt_sym)
        managed.side = Side.BUY
        managed.exchange = opt_exch
        managed.product = opt_prod
        managed.is_option = True
        managed.underlying_symbol = sym
        managed.underlying_side = side
        managed.option_type = contract.option_type
        managed.strike = contract.strike
        managed.lot_size = contract.lot_size
        managed.angel_symbol = contract.angel_symbol
        managed.entry_order_id = entry_order_id
        managed.average_entry = opt_limit_px
        managed.phase = PositionPhase.ENTERING
        managed.strategy_tag = tag
        managed.entry_timestamp = now
        managed.requested_quantity = opt_qty
        managed.protective_order_id = ""
        managed.exit_order_id = ""
        managed.fee_lock_applied = False
        managed.trail_activated = False
        managed.stop_modification_count = 0
        managed.entry_reprice_attempts = 0
        managed.entry_was_optimistic = opt_sel.is_optimistic_entry
        managed.approved_entry_risk_inr = opt_sel.estimated_stop_risk_inr
        managed.catastrophic_sl_price = planned_cat_trig
        managed.pending_stop_limit_price = planned_cat_lim
        # Store exact spot anchors for Hybrid Spot-Triggered Exits & Trailing Stop
        managed.spot_entry_price = entry_price
        managed.spot_initial_stop = initial_stop
        managed.spot_current_stop = initial_stop
        managed.spot_target_price = spot_target
        managed.spot_best_favorable = entry_price
        managed.spot_r_value = spot_r
        managed.spot_atr = atr_val

        self._last_entry_bar_timestamp = completed_stock_candles[-1].timestamp if completed_stock_candles else now

        # 7. Handle immediate fill vs pending resting optimistic order
        is_complete = getattr(entry_state, "status", None) == OrderStatus.COMPLETE
        filled_qty = int(getattr(entry_state, "filled_quantity", 0) or 0)
        if entry_state and (is_complete or filled_qty > 0):
            self._reconcile_entering_option(managed, entry_state, now)
            if managed.phase != PositionPhase.OPEN_PROTECTED:
                return False
            actual_qty = managed.quantity
            actual_prem = managed.average_entry
            broker_action = f"BUY_OPT_{opt_sym}_CATSL_{managed.catastrophic_sl_price:.2f}"
        else:
            managed.quantity = 0
            managed.average_entry = opt_limit_px
            managed.best_favorable_price = opt_limit_px
            managed.phase = PositionPhase.ENTERING
            actual_qty = opt_qty
            actual_prem = opt_limit_px
            broker_action = f"SUBMITTED_OPT_BUY_{opt_sym}_{opt_limit_px:.2f}"
            self.journal.log_event(
                event_type="OPTION_ENTRY_PENDING",
                symbol=opt_sym,
                side="BUY",
                data={
                    "underlying": sym,
                    "option_type": contract.option_type,
                    "strike": contract.strike,
                    "order_id": entry_order_id,
                    "quantity": opt_qty,
                    "limit_price": opt_limit_px,
                    "optimistic": opt_sel.is_optimistic_entry,
                    "spread_pct": opt_sel.spread_pct,
                    "spot_stop": initial_stop,
                    "spot_target": spot_target,
                },
                explanation=opt_sel.explanation,
            )

        risk_positions.append(
            PositionState(
                symbol=opt_sym,
                side=Side.BUY,
                quantity=actual_qty,
                average_entry=actual_prem,
                current_price=actual_prem,
                product=opt_prod,
                exchange=opt_exch,
                underlying_symbol=sym,
                option_type=contract.option_type,
                strike=contract.strike,
                lot_size=contract.lot_size,
                protective_stop_price=managed.pending_stop_limit_price,
                initial_stop_price=managed.catastrophic_sl_price,
                is_protected=(managed.phase == PositionPhase.OPEN_PROTECTED),
                strategy_tag=tag,
            )
        )

        decisions.append(
            StrategyDecision(
                decision=sig.decision,
                symbol=opt_sym,
                side=Side.BUY,
                timestamp_ist=now,
                reason_codes=["OPTION_ENTRY_SUBMITTED"],
                explanation=f"{opt_sel.explanation} | Spot SL={initial_stop:.2f}, Spot 2.0R Target={spot_target:.2f}",
                gates=sig.gates,
                quantity=actual_qty,
                entry_limit=actual_prem,
                initial_stop=initial_stop,
                risk_rupees=opt_sel.estimated_stop_risk_inr,
                estimated_margin=opt_sel.capital_required,
                max_notional=opt_sel.capital_required,
                broker_action=broker_action,
            )
        )
        return True

    def has_in_flight_orders(self) -> bool:
        """Return True if any managed position has orders in-flight or is unprotected."""
        for pos in self.state_machine.positions.values():
            if pos.phase in (PositionPhase.ENTERING, PositionPhase.OPEN_UNPROTECTED, PositionPhase.EXITING):
                return True
            if pos.phase == PositionPhase.OPEN_PROTECTED and not pos.protective_order_id:
                return True
        return False

    def get_current_regime(self) -> Optional[Any]:
        """Return the most recently evaluated market regime without extra API calls."""
        return getattr(self, "latest_regime_eval", None)

    def get_active_watchlist(self) -> list[str]:
        """Return manual symbols or the full scanner candidate universe dynamically."""
        if getattr(self, "_manual_watchlist_override", None):
            return self._manual_watchlist_override
        if hasattr(self.config, "raw_dict") and isinstance(self.config.raw_dict, dict) and "radar" in self.config.raw_dict:
            radar_symbols = build_active_radar(self.config.raw_dict)
            if radar_symbols:
                return radar_symbols
        if not self.config.watchlist.scanner_enabled:
            # Manual mode: user selected symbols
            return self.config.watchlist.symbols
        else:
            # Scanner mode evaluates the full universe, then ranks valid signals.
            return list(self.config.watchlist.scanner_universe)

    def set_manual_symbols(self, symbols: list[str]) -> list[str]:
        """Update the active watchlist dynamically without artificial caps."""
        valid_symbols = [s.strip().upper() for s in symbols if s.strip()]
        if not valid_symbols or "ALL" in valid_symbols or "DEFAULT" in valid_symbols or "RESET" in valid_symbols:
            self._manual_watchlist_override = None
            object.__setattr__(self.config.watchlist, "scanner_enabled", True)
            return self.get_active_watchlist()

        self._manual_watchlist_override = valid_symbols
        object.__setattr__(self.config.watchlist, "symbols", valid_symbols)
        object.__setattr__(self.config.watchlist, "scanner_enabled", False)
        return valid_symbols

    def reconcile_and_backfill_late_start(self, current_time: Optional[datetime] = None) -> dict:
        """Execute full Phase 2 Late-Start ('start any time') reconciliation and candle backfill.

        1. Fetches positions, open orders, and today's trades from broker(s) and rebuilds state.
        2. Immediately re-attaches protective SL orders to any unprotected strategy positions.
        3. Backfills 5m candles from 09:15 IST to `now` and recomputes Opening Range, VWAP, and EMAs.
        4. Updates `best_favorable_price` (HWM/LWM) on recovered open positions from backfilled candles.
        """
        with self._execution_lock:
            now = self._ensure_ist(current_time or self.scheduler.now_ist())
            session_date = now.date()
            self._current_session_date = session_date
            self._late_start_catchup_done.clear()
            symbols = self.get_active_watchlist()

            # 1. Reconcile positions, orders, and trades; re-attach missing SL orders
            audit = self.reconciler.audit_startup_state(symbols, reattach_stops=True)

            # 2. Backfill 5m candles for benchmark and watchlist symbols
            hist_from_5m = now - timedelta(days=25)
            bench_sym = self.config.regime.benchmark_symbol
            try:
                bench_candles = self._filter_completed_candles(
                    self.broker.get_historical(bench_sym, "5minute", hist_from_5m, now), now
                )
            except Exception as e:
                logger.warning("Late-start benchmark backfill failed: %s", e)
                bench_candles = []

            backfilled_symbols: list[str] = []
            rebuilt_ors: list[str] = []
            for sym in symbols:
                try:
                    raw_c = self.broker.get_historical(sym, "5minute", hist_from_5m, now)
                    comp_c = self._filter_completed_candles(raw_c, now)
                    if comp_c:
                        backfilled_symbols.append(sym)
                    or_obj = build_opening_range(sym, comp_c, session_date=session_date)
                    self.opening_ranges[sym] = or_obj
                    if or_obj.is_complete:
                        rebuilt_ors.append(sym)

                    # 3. If position is open on this symbol, update HWM/LWM from today's candles since entry
                    pos = self.state_machine.positions.get(sym)
                    if pos and pos.quantity > 0:
                        raw_entry_ts = self._ensure_ist(pos.entry_timestamp) if pos.entry_timestamp else None
                        if raw_entry_ts and raw_entry_ts.date() == session_date and raw_entry_ts <= now:
                            entry_ts = raw_entry_ts
                        else:
                            entry_ts = now.replace(hour=9, minute=30, second=0, microsecond=0)
                        today_post_entry = [
                            c for c in comp_c
                            if self._ensure_ist(c.timestamp).date() == session_date and self._ensure_ist(c.timestamp) >= entry_ts
                        ]
                        if today_post_entry:
                            if pos.side == Side.BUY:
                                pos.best_favorable_price = max([pos.best_favorable_price, pos.average_entry] + [c.high for c in today_post_entry])
                            else:
                                cand_lows = [c.low for c in today_post_entry] + ([pos.best_favorable_price] if pos.best_favorable_price > 0 else []) + [pos.average_entry]
                                pos.best_favorable_price = min(x for x in cand_lows if x > 0)
                        try:
                            q_live = self.broker.get_quote(sym)
                            if q_live and getattr(q_live, "is_fresh", False) and q_live.last_price > 0:
                                if pos.side == Side.BUY:
                                    pos.best_favorable_price = max(pos.best_favorable_price, q_live.last_price)
                                else:
                                    pos.best_favorable_price = min(pos.best_favorable_price, q_live.last_price) if pos.best_favorable_price > 0 else q_live.last_price
                        except Exception:
                            pass
                        if pos.initial_stop_price > 0 and pos.average_entry > 0:
                            pos.r_value = abs(pos.average_entry - pos.initial_stop_price)
                            if pos.target_price <= 0:
                                inst_obj = self.broker.get_instrument_info(sym)
                                tick_sz = inst_obj.tick_size if inst_obj and inst_obj.tick_size > 0 else 0.05
                                pos.target_price = calculate_target_price(
                                    side=pos.side,
                                    entry_price=pos.average_entry,
                                    initial_stop=pos.initial_stop_price,
                                    target_r=self.config.stops.target_r,
                                    tick_size=tick_sz,
                                )
                except Exception as se:
                    logger.warning("Late-start backfill failed for %s: %s", sym, se)

            return {
                "timestamp_ist": now.isoformat(),
                "is_clean": audit.is_clean,
                "is_flat": audit.is_flat,
                "backfilled_symbols": backfilled_symbols,
                "rebuilt_opening_ranges": rebuilt_ors,
                "recovered_positions": [
                    p.symbol for p in self.state_machine.positions.values() if p.quantity > 0
                ],
                "benchmark_candles_count": len(bench_candles),
            }

    def evaluate_step(self, current_time: Optional[datetime] = None) -> list[StrategyDecision]:
        """Run one complete cycle of the 12-step deterministic pipeline (thread-safe)."""
        with self._execution_lock:
            decisions = self._evaluate_step_locked(current_time)
            self.last_decisions = decisions
            try:
                self.trade_logger.sync_from_broker(self.broker)
            except Exception as te:
                logger.debug("TradeLogger background sync: %s", te)
            return decisions

    def _evaluate_step_locked(self, current_time: Optional[datetime] = None) -> list[StrategyDecision]:
        """Internal execution pipeline under execution lock."""
        now = current_time or self.scheduler.now_ist()
        hist_from_5m = now - timedelta(days=25)
        hist_from_1m = now - timedelta(days=5)
        session_date = (now if now.tzinfo else now.replace(tzinfo=IST)).astimezone(IST).date()
        if self._current_session_date != session_date:
            self._current_session_date = session_date
            self.opening_ranges.clear()
            self._late_start_catchup_done.clear()
            self._last_entry_bar_timestamp = None
            self._flatten_completed = False
        if self._daily_loss_halt_date is not None and self._daily_loss_halt_date != session_date:
            self._daily_loss_halt_date = None
            if self.pause_reason in ("DAILY_LOSS_LIMIT_BREACHED", "DAILY_PNL_ACCOUNTING_FAILED"):
                self.is_paused = False
                self.pause_reason = ""
        gates: list[GateResult] = []

        # -------------------------------------------------------------
        # STEP 1: Session and Compliance Gate
        # -------------------------------------------------------------
        session_state = self.scheduler.get_session_state(now)

        if session_state in (SessionState.HOLIDAY, SessionState.WEEKEND):
            return [
                StrategyDecision(
                    decision=Decision.WAIT,
                    timestamp_ist=now,
                    reason_codes=["NON_TRADING_DAY"],
                    explanation=f"Market closed: {session_state.name}",
                )
            ]

        # Automatic Late-Start Startup Reconciliation & Candle Backfill on First Cycle of Session
        if self._startup_backfill_date != session_date and session_state != SessionState.PRE_OPEN:
            self._startup_backfill_date = session_date
            try:
                self.reconcile_and_backfill_late_start(now)
            except Exception as bfe:
                logger.warning("First-cycle late-start backfill warning: %s", bfe)

        # -------------------------------------------------------------
        # STEP 12 (Priority): End of Day / Flatten Window (Tracked One-Shot)
        # -------------------------------------------------------------
        if self.scheduler.should_flatten(now):
            if not self._flatten_completed:
                success, msg = self.reconciler.execute_flatten_sequence()
                decision_type = Decision.EXIT
                if success:
                    self._flatten_completed = True
                else:
                    self.journal.log_warning("EMERGENCY", "FLATTEN_FAILED", msg)

                return [
                    StrategyDecision(
                        decision=decision_type,
                        timestamp_ist=now,
                        reason_codes=["FLATTEN_WINDOW_ACTIVE"],
                        explanation=f"Flattening active: {msg}",
                        broker_action="EXIT_ALL_MIS",
                    )
                ]
            else:
                return [
                    StrategyDecision(
                        decision=Decision.WAIT,
                        timestamp_ist=now,
                        reason_codes=["FLATTEN_COMPLETED"],
                        explanation="Account confirmed flat for the session; no further actions.",
                    )
                ]

        # -------------------------------------------------------------
        # STEP 2: Connectivity and Quote Freshness Gate
        # -------------------------------------------------------------
        if not self.broker.is_session_valid():
            return [
                StrategyDecision(
                    decision=Decision.HALT,
                    timestamp_ist=now,
                    reason_codes=["BROKER_SESSION_INVALID"],
                    explanation="Broker session or token is invalid or expired",
                )
            ]

        # -------------------------------------------------------------
        # STEP 3: Account & Order Reconciliation Gate
        # -------------------------------------------------------------
        raw_symbols = self.get_active_watchlist()
        audit = self.reconciler.audit_startup_state(raw_symbols)
        if not audit.is_clean and not audit.unknown_symbols:
            # Broker fetch failure during reconciliation: wait for next tick rather than locking engine
            return [
                StrategyDecision(
                    decision=Decision.WAIT,
                    timestamp_ist=now,
                    reason_codes=["RECONCILIATION_FETCH_WAIT"],
                    explanation=audit.message,
                )
            ]

        # Manual / foreign positions on Zerodha do NOT halt the algo; instead, the manual symbols
        # are safely excluded from algo scanning so manual user trading never interferes with algo operation.
        manual_symbols = set(audit.unknown_symbols) if audit.unknown_symbols else set()
        symbols = [s for s in raw_symbols if s not in manual_symbols]
        if manual_symbols:
            logger.info("Manual/foreign positions detected on Zerodha in %s; excluding from strategy radar", manual_symbols)
        if not symbols and raw_symbols:
            return [
                StrategyDecision(
                    decision=Decision.WAIT,
                    timestamp_ist=now,
                    reason_codes=["MANUAL_POSITIONS_ACTIVE"],
                    explanation=f"All monitored symbols currently traded manually by operator: {sorted(manual_symbols)}",
                )
            ]

        # Operator Pause check: if paused and no open positions, wait immediately
        if self.is_paused:
            open_count = sum(1 for p in self.state_machine.positions.values() if p.quantity > 0) + len(
                [p for p in self.state_machine.positions.values() if p.phase == PositionPhase.ENTERING]
            )
            if open_count == 0:
                return [
                    StrategyDecision(
                        decision=Decision.WAIT,
                        timestamp_ist=now,
                        reason_codes=["ENGINE_PAUSED"],
                        explanation=f"Strategy engine is paused: {self.pause_reason or 'Operator pause'}",
                    )
                ]

        # -------------------------------------------------------------
        # STEP 11 (Priority): Manage Open Positions
        # -------------------------------------------------------------
        decisions: list[StrategyDecision] = []

        # Step 11.A: Reconcile pending entry orders (PositionPhase.ENTERING)
        entering_managed = [
            p for p in self.state_machine.positions.values()
            if p.phase == PositionPhase.ENTERING and p.entry_order_id
        ]
        for ent_pos in entering_managed:
            try:
                entry_state = self.broker.get_order_status(ent_pos.entry_order_id)
                if not entry_state:
                    continue

                if getattr(ent_pos, "is_option", False):
                    self._reconcile_entering_option(ent_pos, entry_state, now)
                    continue

                if entry_state.status == OrderStatus.COMPLETE or entry_state.filled_quantity > 0:
                    current_fill_qty = int(getattr(entry_state, "filled_quantity", 0) or 0)
                    if current_fill_qty <= 0:
                        if entry_state.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                            ent_pos.phase = PositionPhase.FLAT
                            ent_pos.quantity = 0
                        continue

                    ent_pos.quantity = current_fill_qty
                    if entry_state.average_price > 0:
                        ent_pos.average_entry = entry_state.average_price
                    ent_pos.best_favorable_price = ent_pos.average_entry
                    ent_pos.r_value = abs(ent_pos.average_entry - ent_pos.initial_stop_price)
                    inst = self.broker.get_instrument_info(ent_pos.symbol)
                    raw_tick = getattr(inst, "tick_size", 0.05) if inst else 0.05
                    tick = float(raw_tick) if isinstance(raw_tick, (int, float)) and not isinstance(raw_tick, bool) and raw_tick > 0 else 0.05
                    ent_pos.target_price = calculate_target_price(
                        side=ent_pos.side,
                        entry_price=ent_pos.average_entry,
                        initial_stop=ent_pos.initial_stop_price,
                        target_r=self.config.stops.target_r,
                        tick_size=tick,
                    )

                    exit_side = Side.SELL if ent_pos.side == Side.BUY else Side.BUY
                    trigger, limit = calculate_stop_limit_prices(
                        ent_pos.side,
                        ent_pos.initial_stop_price,
                        self.config.stops,
                        tick,
                        lower_circuit=inst.lower_circuit if inst else 0.0,
                        upper_circuit=inst.upper_circuit if inst else 0.0,
                    )

                    # On partial fill, cancel the unfilled remainder and wait for terminal confirmation FIRST
                    if entry_state.status != OrderStatus.COMPLETE:
                        try:
                            self.broker.cancel_order(ent_pos.entry_order_id)
                        except Exception as cancel_err:
                            logger.warning("Failed to cancel remaining entry for %s: %s", ent_pos.symbol, cancel_err)
                        term_state = self._confirm_order_terminal(ent_pos.entry_order_id, timeout_sec=0.5)
                        if term_state:
                            term_filled_qty = int(getattr(term_state, "filled_quantity", 0) or 0)
                            if term_filled_qty > 0:
                                ent_pos.quantity = term_filled_qty
                                if term_state.average_price > 0:
                                    ent_pos.average_entry = term_state.average_price
                            entry_state = term_state
                        else:
                            logger.warning("Entry order %s remainder cancel timed out; proceeding to verify protection", ent_pos.entry_order_id)

                    confirmed_fill_qty = int(getattr(entry_state, "filled_quantity", 0) or ent_pos.quantity or 0)
                    if confirmed_fill_qty <= 0:
                        ent_pos.phase = PositionPhase.FLAT
                        ent_pos.quantity = 0
                        continue

                    # Place protective stop once for confirmed filled quantity
                    if not ent_pos.protective_order_id:
                        sl_req = OrderRequest(
                            symbol=ent_pos.symbol,
                            side=exit_side,
                            quantity=confirmed_fill_qty,
                            product=Product.MIS,
                            order_type=OrderType.SL,
                            price=limit,
                            trigger_price=trigger,
                            tag=make_broker_tag(self.session_tag, ent_pos.symbol, "SL"),
                            strategy_id=self.session_tag,
                        )
                        try:
                            sl_order_id = self.broker.place_order(sl_req)
                            ent_pos.protective_order_id = sl_order_id
                        except Exception as sl_err:
                            logger.error("Failed to place protective stop for pending fill %s: %s", ent_pos.symbol, sl_err)
                    else:
                        # Stop order exists: check if quantity needs updating
                        try:
                            sl_check = self.broker.get_order_status(ent_pos.protective_order_id)
                            sl_qty = getattr(sl_check, "quantity", None) or getattr(getattr(sl_check, "request", None), "quantity", 0) or getattr(sl_check, "pending_quantity", 0)
                            if sl_check and sl_check.status == OrderStatus.TRIGGER_PENDING and sl_qty < confirmed_fill_qty:
                                logger.info("Modifying protective stop %s for %s from %d to %d shares", ent_pos.protective_order_id, ent_pos.symbol, sl_qty, confirmed_fill_qty)
                                self.broker.modify_order(ent_pos.protective_order_id, quantity=confirmed_fill_qty)
                        except Exception as me:
                            logger.error("Error updating stop %s for fill increase: %s", ent_pos.protective_order_id, me)

                    # Reconcile confirmed fill quantity against live broker positions (strictly verify, no max() absorption)
                    actual_qty = confirmed_fill_qty
                    try:
                        fresh_pos = [p for p in self.broker.get_positions() if p.symbol == ent_pos.symbol and getattr(p, "product", Product.MIS) == Product.MIS]
                        if fresh_pos:
                            broker_net_qty = abs(fresh_pos[0].quantity)
                            if broker_net_qty > 0 and broker_net_qty != confirmed_fill_qty:
                                logger.critical(
                                    "EMERGENCY: Broker MIS position (%d) != confirmed fill quantity (%d) for %s! Halting for manual reconciliation.",
                                    broker_net_qty, confirmed_fill_qty, ent_pos.symbol,
                                )
                                self.journal.log_warning(
                                    severity="EMERGENCY",
                                    code="POSITION_QTY_DISAGREEMENT",
                                    message=f"Broker MIS position {broker_net_qty} does not match fill {confirmed_fill_qty} for {ent_pos.symbol}",
                                    data={"broker_qty": broker_net_qty, "fill_qty": confirmed_fill_qty},
                                )
                                self.is_paused = True
                                self.pause_reason = f"QTY_MISMATCH_{ent_pos.symbol}"
                                ent_pos.phase = PositionPhase.ERROR
                                continue
                    except Exception as pe:
                        logger.warning("Error fetching broker positions for %s fill reconciliation: %s", ent_pos.symbol, pe)

                    ent_pos.quantity = actual_qty
                    if entry_state.average_price > 0:
                        ent_pos.average_entry = entry_state.average_price
                    ent_pos.best_favorable_price = ent_pos.average_entry
                    ent_pos.r_value = abs(ent_pos.average_entry - ent_pos.initial_stop_price)
                    ent_pos.target_price = calculate_target_price(
                        side=ent_pos.side,
                        entry_price=ent_pos.average_entry,
                        initial_stop=ent_pos.initial_stop_price,
                        target_r=self.config.stops.target_r,
                        tick_size=tick,
                    )

                    # Verify protective stop is active and matching confirmed fill quantity
                    sl_confirmed = False
                    if ent_pos.protective_order_id:
                        try:
                            sl_confirmed = self._confirm_protective_sl(
                                ent_pos.protective_order_id,
                                ent_pos.quantity,
                                timeout_sec=2.0,
                            )
                            if sl_confirmed:
                                ent_pos.phase = PositionPhase.OPEN_PROTECTED
                                ent_pos.entry_timestamp = ent_pos.entry_timestamp or now
                        except Exception as ce:
                            logger.error("Error verifying final stop status for %s: %s", ent_pos.symbol, ce)

                    if sl_confirmed:
                        self.journal.log_event(
                            event_type="ENTRY_FILLED_PROTECTED",
                            symbol=ent_pos.symbol,
                            data={
                                "quantity": ent_pos.quantity,
                                "average_entry": ent_pos.average_entry,
                                "sl_order_id": ent_pos.protective_order_id,
                            },
                            explanation=f"Entry filled for {ent_pos.symbol} (qty={ent_pos.quantity}); protective SL placed & confirmed",
                        )
                        try:
                            self.trade_logger.record_entry(
                                symbol=ent_pos.symbol,
                                side=ent_pos.side,
                                quantity=ent_pos.quantity,
                                price=ent_pos.average_entry,
                                order_id=ent_pos.entry_order_id,
                                trade_id=ent_pos.entry_order_id,
                                timestamp=now,
                                initial_stop=ent_pos.initial_stop_price,
                                target_price=ent_pos.target_price,
                                risk_rupees=getattr(ent_pos, "r_value", 0.0) * ent_pos.quantity,
                                tag=getattr(ent_pos, "strategy_tag", self.session_tag),
                            )
                        except Exception as log_err:
                            logger.error("Error logging entry to trade_logger: %s", log_err)
                    else:
                        self._last_entry_bar_timestamp = None
                        logger.critical("EMERGENCY: Protective stop unconfirmed for filled entry in %s. Liquidating immediately.", ent_pos.symbol)
                        self.journal.log_warning(
                            severity="EMERGENCY",
                            code="PROTECTIVE_STOP_UNCONFIRMED",
                            message=f"Protective stop for filled entry in {ent_pos.symbol} failed. Liquidating immediately.",
                        )
                        try:
                            emer_exit = self._create_exit_order_request(
                                symbol=ent_pos.symbol,
                                side=exit_side,
                                quantity=ent_pos.quantity,
                                tag=make_broker_tag(self.session_tag, ent_pos.symbol, "FLT"),
                                current_price=ent_pos.average_entry,
                            )
                            emer_id = self.broker.place_order(emer_exit)
                            ent_pos.exit_order_id = emer_id
                            ent_pos.phase = PositionPhase.EXITING
                        except Exception as em_err:
                            logger.critical("FATAL: Failed to execute emergency liquidation for %s: %s", ent_pos.symbol, em_err)
                            ent_pos.phase = PositionPhase.ERROR
                        self.is_paused = True
                        self.pause_reason = f"PROTECTIVE_STOP_FAILED_{ent_pos.symbol}"
                elif entry_state.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED, OrderStatus.ERROR):
                    ent_pos.phase = PositionPhase.FLAT
                    ent_pos.quantity = 0
                    self._last_entry_bar_timestamp = None
                else:
                    timeout_sec = getattr(getattr(self.config, "entry", None), "unfilled_timeout_sec", 30)
                    if ent_pos.entry_timestamp and (now - ent_pos.entry_timestamp).total_seconds() > timeout_sec:
                        try:
                            self.broker.cancel_order(ent_pos.entry_order_id)
                        except Exception as ce:
                            logger.warning("Error cancelling timed-out entry %s: %s", ent_pos.symbol, ce)
                        term_refreshed = self._confirm_order_terminal(ent_pos.entry_order_id)
                        if term_refreshed and term_refreshed.filled_quantity > 0:
                            ent_pos.quantity = term_refreshed.filled_quantity
                            if term_refreshed.average_price > 0:
                                ent_pos.average_entry = term_refreshed.average_price
                            ent_pos.best_favorable_price = ent_pos.average_entry
                            ent_pos.phase = PositionPhase.OPEN_UNPROTECTED
                            ent_pos.r_value = abs(ent_pos.average_entry - ent_pos.initial_stop_price)

                            inst = self.broker.get_instrument_info(ent_pos.symbol)
                            tick = inst.tick_size if inst and inst.tick_size > 0 else 0.05
                            ent_pos.target_price = calculate_target_price(
                                side=ent_pos.side,
                                entry_price=ent_pos.average_entry,
                                initial_stop=ent_pos.initial_stop_price,
                                target_r=self.config.stops.target_r,
                                tick_size=tick,
                            )

                            exit_side = Side.SELL if ent_pos.side == Side.BUY else Side.BUY
                            trigger, limit = calculate_stop_limit_prices(
                                ent_pos.side,
                                ent_pos.initial_stop_price,
                                self.config.stops,
                                tick,
                                lower_circuit=inst.lower_circuit if inst else 0.0,
                                upper_circuit=inst.upper_circuit if inst else 0.0,
                            )
                            sl_req = OrderRequest(
                                symbol=ent_pos.symbol,
                                side=exit_side,
                                quantity=ent_pos.quantity,
                                product=Product.MIS,
                                order_type=OrderType.SL,
                                price=limit,
                                trigger_price=trigger,
                                tag=make_broker_tag(self.session_tag, ent_pos.symbol, "SL"),
                                strategy_id=self.session_tag,
                            )
                            sl_confirmed = False
                            try:
                                sl_order_id = self.broker.place_order(sl_req)
                                ent_pos.protective_order_id = sl_order_id
                                sl_confirmed = self._confirm_protective_sl(sl_order_id, ent_pos.quantity, timeout_sec=2.0)
                                if sl_confirmed:
                                    ent_pos.phase = PositionPhase.OPEN_PROTECTED
                            except Exception as sl_err:
                                logger.error("Failed to place stop on timeout fill %s: %s", ent_pos.symbol, sl_err)

                            if not sl_confirmed:
                                self._last_entry_bar_timestamp = None
                                logger.critical("EMERGENCY: Protective stop unconfirmed for timeout fill in %s. Liquidating immediately.", ent_pos.symbol)
                                try:
                                    emer_exit = self._create_exit_order_request(
                                        symbol=ent_pos.symbol,
                                        side=exit_side,
                                        quantity=ent_pos.quantity,
                                        tag=make_broker_tag(self.session_tag, ent_pos.symbol, "FLT"),
                                        current_price=ent_pos.average_entry,
                                    )
                                    emer_id = self.broker.place_order(emer_exit)
                                    ent_pos.exit_order_id = emer_id
                                    ent_pos.phase = PositionPhase.EXITING
                                except Exception as em_err:
                                    logger.critical("FATAL: Failed emergency liquidation for %s: %s", ent_pos.symbol, em_err)
                                    ent_pos.phase = PositionPhase.ERROR
                                self.is_paused = True
                                self.pause_reason = f"PROTECTIVE_STOP_FAILED_{ent_pos.symbol}"
                        elif term_refreshed and term_refreshed.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                            ent_pos.phase = PositionPhase.FLAT
                            ent_pos.quantity = 0
                            self._last_entry_bar_timestamp = None
                        else:
                            # Cancellation unconfirmed / non-terminal: do not mark FLAT! Keep ENTERING.
                            logger.warning(
                                "Entry cancellation unconfirmed for %s (order %s, status=%s); retaining ENTERING phase to prevent unmanaged exposure.",
                                ent_pos.symbol,
                                ent_pos.entry_order_id,
                                getattr(term_refreshed, "status", "UNKNOWN"),
                            )
            except Exception as exc:
                logger.error("Error reconciling entering position %s: %s", ent_pos.symbol, exc)

        open_managed = [p for p in self.state_machine.positions.values() if p.quantity > 0]

        for pos in open_managed:
            # If position is already in EXITING phase, poll existing exit order and reconcile
            if pos.phase == PositionPhase.EXITING:
                if pos.exit_order_id:
                    try:
                        exit_state = self.broker.get_order_status(pos.exit_order_id)
                        if exit_state:
                            if exit_state.status == OrderStatus.COMPLETE:
                                self._exit_first_seen.pop(pos.exit_order_id, None)
                                self._exit_retry_state.pop(pos.symbol, None)
                                closed_qty = pos.quantity or (exit_state.filled_quantity if exit_state else 0) or getattr(pos, "requested_quantity", 0)
                                pos.phase = PositionPhase.CLOSED
                                pos.quantity = 0
                                fill_px = exit_state.average_price or pos.average_entry
                                self.journal.log_event(
                                    event_type="EXIT_ORDER_COMPLETED",
                                    symbol=pos.symbol,
                                    data={
                                        "exit_order_id": pos.exit_order_id,
                                        "fill_price": fill_px,
                                    },
                                    explanation=f"Exit order {pos.exit_order_id} filled for {pos.symbol}",
                                 )
                                try:
                                    self.trade_logger.record_exit(
                                        symbol=pos.symbol,
                                        side=Side.SELL if pos.side == Side.BUY else Side.BUY,
                                        quantity=closed_qty,
                                        exit_price=fill_px,
                                        entry_price=pos.average_entry,
                                        order_id=pos.exit_order_id,
                                        trade_id=pos.exit_order_id,
                                        exit_reason="EXIT_ORDER_FILLED",
                                        timestamp=now,
                                        entry_time=getattr(pos, "entry_time", None) or getattr(pos, "entry_timestamp", None),
                                        initial_stop=pos.initial_stop_price,
                                    )
                                except Exception as log_err:
                                    logger.error("Error logging exit to trade_logger: %s", log_err)
                                continue
                            elif exit_state.status == OrderStatus.UNKNOWN:
                                logger.critical("Exit order %s for %s in UNKNOWN state. Flagging reconciliation alert.", pos.exit_order_id, pos.symbol)
                                self.journal.log_warning(
                                    severity="EMERGENCY",
                                    code="EXIT_ORDER_STATUS_UNKNOWN",
                                    message=f"Exit order {pos.exit_order_id} for {pos.symbol} in UNKNOWN state.",
                                    data={"symbol": pos.symbol, "exit_order_id": pos.exit_order_id},
                                )
                                # Do NOT dispatch a conflicting second exit order while broker state is unknown!
                                continue
                            elif exit_state.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED, OrderStatus.ERROR):
                                logger.warning(
                                    "Exit order %s for %s was %s; clearing exit_order_id for retry",
                                    pos.exit_order_id,
                                    pos.symbol,
                                    exit_state.status.value,
                                )
                                if getattr(exit_state, "filled_quantity", 0) > 0:
                                    pos.quantity = max(0, pos.quantity - exit_state.filled_quantity)
                                pos.exit_order_id = ""
                                if pos.quantity <= 0:
                                    pos.phase = PositionPhase.CLOSED
                                    pos.quantity = 0
                                    continue
                            elif exit_state.pending_quantity > 0:
                                pos.quantity = exit_state.pending_quantity
                                pos.phase = PositionPhase.EXITING
                                first_seen = self._exit_first_seen.setdefault(pos.exit_order_id, now)
                                if (now - first_seen).total_seconds() >= self._exit_reprice_after_sec(pos):
                                    # Market moved through our limit: cancel and re-price off a fresh quote.
                                    stale_id = pos.exit_order_id
                                    try:
                                        self.broker.cancel_order(stale_id)
                                    except Exception as c_err:
                                        logger.warning("Error cancelling resting exit %s for %s: %s", stale_id, pos.symbol, c_err)
                                    term = self._confirm_order_terminal(stale_id, timeout_sec=2.0)
                                    if term and term.status == OrderStatus.COMPLETE:
                                        continue  # filled while cancelling; handled as COMPLETE next cycle
                                    if term and term.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                                        req_qty = int(getattr(getattr(term, "request", None), "quantity", 0) or 0)
                                        done = int(getattr(term, "filled_quantity", 0) or 0)
                                        if req_qty > 0:
                                            pos.quantity = max(0, req_qty - done)
                                        self._exit_first_seen.pop(stale_id, None)
                                        pos.exit_order_id = ""
                                        if pos.quantity <= 0:
                                            pos.phase = PositionPhase.CLOSED
                                            pos.quantity = 0
                                            continue
                                        logger.warning("Exit order %s for %s rested unfilled; re-pricing %d qty", stale_id, pos.symbol, pos.quantity)
                                    else:
                                        continue  # cancel unconfirmed: never stack a second exit order
                            elif hasattr(exit_state, "request") and exit_state.request and exit_state.request.quantity > 0:
                                rem = max(0, exit_state.request.quantity - exit_state.filled_quantity)
                                pos.quantity = rem
                                if pos.quantity == 0:
                                    pos.phase = PositionPhase.CLOSED
                                    continue
                                else:
                                    pos.phase = PositionPhase.EXITING
                        else:
                            logger.warning("Could not fetch exit order status for %s (order %s); deferring retry to next cycle", pos.symbol, pos.exit_order_id)
                            continue
                    except Exception as e_poll:
                        logger.error("Error polling exit order %s for %s: %s", pos.exit_order_id, pos.symbol, e_poll)

                if not pos.exit_order_id and pos.quantity > 0:
                    exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
                    n_retry, last_try = self._exit_retry_state.get(pos.symbol, (0, None))
                    wait_sec = min(30.0, float(2 ** n_retry)) if n_retry > 0 else 0.0
                    if last_try is not None and (now - last_try).total_seconds() < wait_sec:
                        continue
                    self._exit_retry_state[pos.symbol] = (n_retry + 1, now)
                    if n_retry == 3:
                        logger.critical("EMERGENCY: exit for %s has failed %d times; manual intervention may be required", pos.symbol, n_retry)
                        self.journal.log_warning(
                            severity="EMERGENCY",
                            code="EXIT_REPEATEDLY_FAILING",
                            message=f"Exit for {pos.symbol} has failed {n_retry} times; still retrying with backoff",
                        )
                    try:
                        retry_exit = self._create_exit_order_request(
                            symbol=pos.symbol,
                            side=exit_side,
                            quantity=pos.quantity,
                            tag=make_broker_tag(self.session_tag, pos.underlying_symbol or pos.symbol, "EXT"),
                            current_price=getattr(pos, "average_entry", 0.0),
                            exchange=getattr(pos, "exchange", "NSE"),
                            product=getattr(pos, "product", Product.MIS),
                        )
                        retry_id = self.broker.place_order(retry_exit)
                        pos.exit_order_id = retry_id
                        self.journal.log_event(
                            event_type="EXIT_ORDER_RETRY",
                            symbol=pos.symbol,
                            side=exit_side.value,
                            data={"quantity": pos.quantity, "exit_order_id": retry_id},
                            explanation=f"Re-dispatched exit order {retry_id} for {pos.symbol} after exit failure",
                        )
                    except Exception as retry_err:
                        logger.critical("Failed to dispatch retry exit order for %s: %s", pos.symbol, retry_err)

                # Do not submit a second exit order while an exit order is pending or in-flight
                continue

            # Step 11.0: Reconcile broker stop-loss order status before target / manage checks
            if pos.protective_order_id:
                try:
                    sl_order = self.broker.get_order_status(pos.protective_order_id)
                    if sl_order and sl_order.status == OrderStatus.COMPLETE:
                        fill_px = sl_order.average_price or pos.current_stop_price
                        self.journal.log_event(
                            event_type="STOP_LOSS_HIT",
                            symbol=pos.symbol,
                            side=pos.side.value,
                            data={
                                "stop_price": pos.current_stop_price,
                                "sl_order_id": pos.protective_order_id,
                                "fill_price": fill_px,
                            },
                        )
                        try:
                            self.trade_logger.record_exit(
                                symbol=pos.symbol,
                                side=Side.SELL if pos.side == Side.BUY else Side.BUY,
                                quantity=pos.quantity,
                                exit_price=fill_px,
                                entry_price=pos.average_entry,
                                order_id=pos.protective_order_id,
                                trade_id=pos.protective_order_id,
                                exit_reason="STOP_LOSS_HIT",
                                timestamp=now,
                                entry_time=getattr(pos, "entry_time", None) or getattr(pos, "entry_timestamp", None),
                                initial_stop=pos.initial_stop_price,
                            )
                        except Exception as log_err:
                            logger.error("Error logging SL exit to trade_logger: %s", log_err)
                        pos.phase = PositionPhase.CLOSED
                        pos.quantity = 0
                        decisions.append(
                            StrategyDecision(
                                decision=Decision.EXIT,
                                symbol=pos.symbol,
                                side=pos.side,
                                timestamp_ist=now,
                                reason_codes=["STOP_LOSS_FILLED_AT_BROKER"],
                                explanation=f"Protective SL order {pos.protective_order_id} filled at broker",
                                broker_action="STOP_LOSS_FILLED",
                            )
                        )
                        continue
                    elif sl_order and sl_order.status == OrderStatus.OPEN:
                        # Order triggered but resting as unfilled limit order on the book
                        q_now = self._quote_for_position(pos)
                        if not q_now or not getattr(q_now, "is_fresh", False) or not q_now.timestamp:
                            logger.warning("Gap exit check for %s: quote is stale or missing; skipping gap exit evaluation", pos.symbol)
                            continue
                        px = q_now.last_price if q_now.last_price > 0 else 0.0
                        limit_px = (
                            sl_order.request.price
                            if (getattr(sl_order, "request", None) and sl_order.request.price > 0)
                            else (getattr(sl_order, "price", 0.0) or pos.current_stop_price)
                        )
                        is_gapped = False
                        if pos.side == Side.BUY and px > 0 and px < limit_px * 0.999:
                            is_gapped = True
                        elif pos.side == Side.SELL and px > 0 and px > limit_px * 1.001:
                            is_gapped = True

                        if is_gapped:
                            logger.critical(
                                "EMERGENCY: SL order %s triggered but unfilled and market gapped through limit (%s). Executing market exit!",
                                pos.protective_order_id,
                                px,
                            )
                            sl_st = None
                            try:
                                self.broker.cancel_order(pos.protective_order_id)
                            except Exception as c_err:
                                logger.warning("Error cancelling stop during gap exit %s: %s", pos.symbol, c_err)
                            sl_st = self._confirm_order_terminal(pos.protective_order_id, timeout_sec=2.0)

                            if sl_st and sl_st.status == OrderStatus.COMPLETE:
                                self.journal.log_event(
                                    event_type="STOP_LOSS_HIT",
                                    symbol=pos.symbol,
                                    side=pos.side.value,
                                    data={
                                        "stop_price": pos.current_stop_price,
                                        "sl_order_id": pos.protective_order_id,
                                        "fill_price": sl_st.average_price or pos.current_stop_price,
                                    },
                                )
                                pos.phase = PositionPhase.CLOSED
                                pos.quantity = 0
                                decisions.append(
                                    StrategyDecision(
                                        decision=Decision.EXIT,
                                        symbol=pos.symbol,
                                        side=pos.side,
                                        timestamp_ist=now,
                                        reason_codes=["STOP_LOSS_FILLED_AT_BROKER"],
                                        explanation=f"Protective SL order {pos.protective_order_id} filled at broker during gap cancel",
                                        broker_action="STOP_LOSS_FILLED",
                                    )
                                )
                                continue

                            if not sl_st or sl_st.status not in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                                logger.warning(
                                    "Protective SL order %s for %s cancellation unconfirmed (%s); retrying gap exit next tick",
                                    pos.protective_order_id,
                                    pos.symbol,
                                    getattr(sl_st, "status", "UNKNOWN"),
                                )
                                continue

                            sl_filled = getattr(sl_st, "filled_quantity", 0) if sl_st else 0
                            rem_qty = max(0, pos.quantity - int(sl_filled if isinstance(sl_filled, (int, float)) else 0))
                            if rem_qty <= 0:
                                pos.phase = PositionPhase.CLOSED
                                pos.quantity = 0
                                continue

                            exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
                            emer_exit = self._create_exit_order_request(
                                symbol=pos.symbol,
                                side=exit_side,
                                quantity=rem_qty,
                                tag=make_broker_tag(self.session_tag, pos.underlying_symbol or pos.symbol, "EMG"),
                                current_price=px,
                                exchange=getattr(pos, "exchange", "NSE"),
                                product=getattr(pos, "product", Product.MIS),
                            )
                            emer_id = self.broker.place_order(emer_exit)
                            pos.exit_order_id = emer_id
                            pos.phase = PositionPhase.EXITING
                            decisions.append(
                                StrategyDecision(
                                    decision=Decision.EXIT,
                                    symbol=pos.symbol,
                                    side=pos.side,
                                    timestamp_ist=now,
                                    reason_codes=["STOP_TRIGGERED_UNFILLED_GAP_EXIT"],
                                    explanation=f"Protective SL limit order {pos.protective_order_id} triggered but unfilled as price gapped to {px}. Emergency exit dispatched for {rem_qty} shares.",
                                    broker_action="EMERGENCY_GAP_EXIT",
                                )
                            )
                            continue
                    elif sl_order and sl_order.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                        sl_filled = getattr(sl_order, "filled_quantity", 0)
                        if isinstance(sl_filled, (int, float)) and sl_filled > 0:
                            pos.quantity = max(0, pos.quantity - int(sl_filled))
                        if pos.quantity <= 0:
                            pos.phase = PositionPhase.CLOSED
                            pos.quantity = 0
                            continue
                        logger.critical(
                            "EMERGENCY: Protective SL order %s for %s is %s! Marking OPEN_UNPROTECTED for immediate liquidation.",
                            pos.protective_order_id,
                            pos.symbol,
                            sl_order.status.value,
                        )
                        pos.phase = PositionPhase.OPEN_UNPROTECTED
                    elif sl_order is None or sl_order.status in (OrderStatus.UNKNOWN, OrderStatus.ERROR):
                        logger.critical(
                            "Protective SL order %s for %s status is %s. Flagging reconciliation alert.",
                            pos.protective_order_id,
                            pos.symbol,
                            getattr(sl_order, "status", "UNKNOWN"),
                        )
                        self.journal.log_warning(
                            severity="EMERGENCY",
                            code="PROTECTIVE_STOP_STATUS_UNKNOWN",
                            message=f"Protective SL order {pos.protective_order_id} for {pos.symbol} in UNKNOWN state.",
                            data={"symbol": pos.symbol, "sl_order_id": pos.protective_order_id},
                        )
                        continue
                except Exception as exc:
                    self.journal.log_warning(
                        severity="WARNING",
                        code="SL_STATUS_CHECK_FAILED",
                        message=f"Could not check SL order {pos.protective_order_id} for {pos.symbol}: {exc}",
                    )

            # Verify confirmed protective stop coverage
            if pos.phase not in (PositionPhase.OPEN_PROTECTED, PositionPhase.EXITING, PositionPhase.CLOSED) and pos.quantity > 0:
                logger.critical("EMERGENCY: Open position in %s has no verified protective stop (phase=%s)! Liquidating immediately.", pos.symbol, pos.phase)
                try:
                    exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
                    flat_req = self._create_exit_order_request(
                        symbol=pos.symbol,
                        side=exit_side,
                        quantity=pos.quantity,
                        tag=make_broker_tag(self.session_tag, pos.underlying_symbol or pos.symbol, "EMG"),
                        current_price=getattr(pos, "average_entry", 0.0),
                        exchange=getattr(pos, "exchange", "NSE"),
                        product=getattr(pos, "product", Product.MIS),
                    )
                    flat_id = self.broker.place_order(flat_req)
                    pos.exit_order_id = flat_id
                    pos.phase = PositionPhase.EXITING
                except Exception as unprot_err:
                    logger.critical("FATAL: Failed to liquidate unprotected position in %s: %s", pos.symbol, unprot_err)
                continue

            # Hybrid Spot-Triggered Position Management for NFO Options
            if getattr(pos, "is_option", False):
                try:
                    self._manage_open_option_position(pos, now, decisions)
                except Exception as opt_m_err:
                    logger.error("Error managing option position %s: %s", pos.symbol, opt_m_err)
                continue

            # Manage existing position stop or take profit
            try:
                quote = self.broker.get_quote(pos.symbol)
                if not quote or not quote.is_fresh or quote.last_price <= 0:
                    logger.warning("Skipping stop/target management for %s: quote is missing or stale", pos.symbol)
                    continue
                current_price = quote.last_price
                inst_info = self.broker.get_instrument_info(pos.symbol)

                # 1. Fixed Target check (Option A: 2.0R Target)
                if self.config.stops.use_fixed_target and pos.target_price > 0:
                    target_reached = False
                    if pos.side == Side.BUY and current_price >= pos.target_price:
                        target_reached = True
                    elif pos.side == Side.SELL and current_price <= pos.target_price:
                        target_reached = True

                    if target_reached:
                        exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
                        sl_filled = 0
                        sl_st = None
                        if pos.protective_order_id:
                            try:
                                self.broker.cancel_order(pos.protective_order_id)
                            except Exception as c_err:
                                logger.warning("Error cancelling stop before target exit %s: %s", pos.symbol, c_err)
                            sl_st = self._confirm_order_terminal(pos.protective_order_id, timeout_sec=2.0)
                            if sl_st and sl_st.status == OrderStatus.COMPLETE:
                                self.journal.log_event(
                                    event_type="STOP_LOSS_HIT",
                                    symbol=pos.symbol,
                                    side=pos.side.value,
                                    data={
                                        "stop_price": pos.current_stop_price,
                                        "sl_order_id": pos.protective_order_id,
                                        "fill_price": sl_st.average_price or pos.current_stop_price,
                                    },
                                )
                                pos.phase = PositionPhase.CLOSED
                                pos.quantity = 0
                                continue
                            elif not sl_st or sl_st.status not in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                                logger.warning(
                                    "Protective SL order %s for %s cancellation unconfirmed (%s); deferring target exit to next cycle",
                                    pos.protective_order_id,
                                    pos.symbol,
                                    getattr(sl_st, "status", "UNKNOWN"),
                                )
                                continue
                            else:
                                sl_filled = getattr(sl_st, "filled_quantity", 0)

                        remaining_qty = max(0, pos.quantity - int(sl_filled if isinstance(sl_filled, (int, float)) else 0))
                        if remaining_qty <= 0:
                            pos.phase = PositionPhase.CLOSED
                            pos.quantity = 0
                            continue

                        exit_req = self._create_exit_order_request(
                            symbol=pos.symbol,
                            side=exit_side,
                            quantity=remaining_qty,
                            tag=make_broker_tag(self.session_tag, pos.symbol, "TGT"),
                            current_price=current_price,
                        )
                        exit_order_id = self.broker.place_order(exit_req)
                        pos.exit_order_id = exit_order_id
                        pos.phase = PositionPhase.EXITING

                        # Confirm exit fill status before zeroing position quantity
                        exit_state = self.broker.get_order_status(exit_order_id)
                        if exit_state and exit_state.status == OrderStatus.COMPLETE:
                            pos.phase = PositionPhase.CLOSED
                            pos.quantity = 0
                            fill_px = exit_state.average_price or pos.average_entry
                            try:
                                self.trade_logger.record_exit(
                                    symbol=pos.symbol,
                                    side=exit_side,
                                    quantity=exit_state.filled_quantity or remaining_qty,
                                    exit_price=fill_px,
                                    entry_price=pos.average_entry,
                                    order_id=exit_order_id,
                                    trade_id=exit_order_id,
                                    exit_reason="TARGET_HIT",
                                    timestamp=now,
                                    entry_time=getattr(pos, "entry_time", None) or getattr(pos, "entry_timestamp", None),
                                    initial_stop=pos.initial_stop_price,
                                )
                            except Exception as log_err:
                                logger.error("Error logging immediate target exit to trade_logger: %s", log_err)
                        elif exit_state and exit_state.pending_quantity > 0:
                            pos.quantity = exit_state.pending_quantity
                            pos.phase = PositionPhase.EXITING
                        elif exit_state and hasattr(exit_state, "request") and exit_state.request and exit_state.request.quantity > 0:
                            rem = max(0, exit_state.request.quantity - exit_state.filled_quantity)
                            pos.quantity = rem
                            if pos.quantity == 0:
                                pos.phase = PositionPhase.CLOSED
                            else:
                                pos.phase = PositionPhase.EXITING
                        else:
                            pos.phase = PositionPhase.EXITING

                        self.journal.log_event(
                            event_type="TARGET_HIT_EXIT",
                            symbol=pos.symbol,
                            side=exit_side.value,
                            data={
                                "target_price": pos.target_price,
                                "exit_price": current_price,
                                "exit_order_id": exit_order_id,
                                "target_r": self.config.stops.target_r,
                            },
                            explanation=f"Fixed target of {self.config.stops.target_r}R reached at {current_price} for {pos.symbol}",
                        )
                        decisions.append(
                            StrategyDecision(
                                decision=Decision.EXIT,
                                symbol=pos.symbol,
                                side=pos.side,
                                timestamp_ist=now,
                                reason_codes=["TARGET_HIT"],
                                explanation=f"Fixed target of {self.config.stops.target_r}R reached at {current_price}",
                                broker_action=f"EXIT_TARGET_{pos.target_price}",
                            )
                        )
                        continue

                # 2. Trailing Stop Management (active only when trail_enabled is True)
                if self.config.stops.trail_enabled:
                    candles_5m = self.broker.get_historical(pos.symbol, "5minute", hist_from_5m, now)
                    candles_1m = self.broker.get_historical(pos.symbol, "minute", hist_from_1m, now)

                    atr_series = compute_atr(
                        [c.high for c in candles_5m],
                        [c.low for c in candles_5m],
                        [c.close for c in candles_5m],
                        period=self.config.stops.initial_atr_period,
                    )
                    atr_val = atr_series[-1] if atr_series else (current_price * 0.01)

                    trail_eval = evaluate_trailing_stop(
                        position=pos.to_position_state(),
                        current_price=current_price,
                        atr_5m=atr_val,
                        candles_1m=candles_1m,
                        config=self.config.stops,
                        costs_config=self.config.costs,
                        current_ist_time=now.time(),
                        tick_size=inst_info.tick_size,
                    )

                    # Update High/Low water mark
                    pos.best_favorable_price = trail_eval.best_favorable_price
                    pos.trail_activated = trail_eval.trail_activated

                    broker_action = "NONE"
                    if trail_eval.should_modify:
                        headroom = self.config.stops.modification_headroom
                        max_mods = self.config.stops.max_modifications_per_order
                        if pos.stop_modification_count < (max_mods - headroom):
                            if pos.protective_order_id:
                                mod_ok = self.broker.modify_order(
                                    order_id=pos.protective_order_id,
                                    price=trail_eval.limit_price,
                                    trigger_price=trail_eval.trigger_price,
                                )
                                if mod_ok:
                                    pos.current_stop_price = trail_eval.proposed_stop
                                    pos.stop_modification_count += 1
                                    broker_action = f"MODIFIED_STOP_{trail_eval.proposed_stop}"
                                    self.journal.log_stop_change(
                                        symbol=pos.symbol,
                                        side=pos.side.value,
                                        previous_stop=pos.current_stop_price,
                                        new_stop=trail_eval.proposed_stop,
                                        reason=trail_eval.reason,
                                        r_multiple=trail_eval.r_multiple,
                                        best_favorable_price=pos.best_favorable_price,
                                        modification_number=pos.stop_modification_count,
                                    )

                    decisions.append(
                        StrategyDecision(
                            decision=Decision.MANAGE,
                            symbol=pos.symbol,
                            side=pos.side,
                            timestamp_ist=now,
                            reason_codes=["MANAGING_OPEN_POSITION"],
                            explanation=trail_eval.reason,
                            open_r=trail_eval.r_multiple,
                            best_favorable_price=pos.best_favorable_price,
                            current_stop=pos.current_stop_price,
                            proposed_stop=trail_eval.proposed_stop,
                            trail_reason=trail_eval.reason,
                            broker_action=broker_action,
                        )
                    )
                else:
                    # Trailing stop disabled (Option A): maintain structural stop towards fixed target
                    if pos.side == Side.BUY:
                        pos.best_favorable_price = max(pos.best_favorable_price, current_price)
                        fav_excursion = pos.best_favorable_price - pos.average_entry
                        curr_excursion = current_price - pos.average_entry
                    else:
                        pos.best_favorable_price = min(pos.best_favorable_price, current_price) if pos.best_favorable_price > 0 else current_price
                        fav_excursion = pos.average_entry - pos.best_favorable_price
                        curr_excursion = pos.average_entry - current_price

                    hwm_r = fav_excursion / pos.r_value if pos.r_value > 0 else 0.0
                    curr_r = curr_excursion / pos.r_value if pos.r_value > 0 else 0.0
                    open_r = hwm_r

                    # One-Time Profit-Preserving / Fee-Protected Step
                    st_cfg = {}
                    if hasattr(self.config, "raw_dict") and isinstance(self.config.raw_dict, dict):
                        st_cfg = self.config.raw_dict.get("stops_and_targets", {})
                    fee_lock_enabled = st_cfg.get("fee_lock_enabled", getattr(self.config.stops, "fee_lock_enabled", True))
                    trigger_r = float(st_cfg.get("fee_lock_trigger_r", getattr(self.config.stops, "fee_lock_trigger_r", 1.60)))
                    sched_cfg = self.config.raw_dict.get("session_schedule", self.config.raw_dict.get("schedule", {})) if hasattr(self.config, "raw_dict") and isinstance(self.config.raw_dict, dict) else {}
                    late_time = sched_cfg.get("late_day_protection_time", getattr(self.config.stops, "late_day_protection_time", "14:15"))
                    late_trigger_r = float(st_cfg.get("late_day_lock_trigger_r", getattr(self.config.stops, "late_day_lock_trigger_r", 1.15)))
                    offset_pct = float(st_cfg.get("fee_lock_offset_pct", getattr(self.config.stops, "fee_lock_offset_pct", 0.0015)))
                    profit_r = float(st_cfg.get("fee_lock_profit_r", getattr(self.config.stops, "fee_lock_profit_r", 0.60)))
                    late_profit_r = float(st_cfg.get("late_day_lock_profit_r", getattr(self.config.stops, "late_day_lock_profit_r", 0.35)))

                    now_time_str = now.strftime("%H:%M")
                    target_lock_r = None
                    if fee_lock_enabled and (not getattr(pos, "fee_lock_applied", False)):
                        if hwm_r >= trigger_r:
                            target_lock_r = profit_r
                        elif now_time_str >= late_time and curr_r >= late_trigger_r:
                            target_lock_r = late_profit_r

                    broker_action = "NONE"
                    reason_code = "HOLDING_FOR_TARGET"
                    reason_codes = [reason_code]
                    explanation = f"Holding with structural SL ({pos.current_stop_price:.2f}) towards 2.0R target ({pos.target_price:.2f})"

                    if target_lock_r is not None:
                        tick = inst_info.tick_size if inst_info and inst_info.tick_size > 0 else 0.05
                        if pos.side == Side.BUY:
                            cand = max(pos.average_entry * (1.0 + offset_pct), pos.average_entry + (target_lock_r * pos.r_value))
                            protected_stop = ceil_to_tick(cand, tick)
                            valid_move = protected_stop > pos.current_stop_price and protected_stop <= current_price
                        else:
                            cand = min(pos.average_entry * (1.0 - offset_pct), pos.average_entry - (target_lock_r * pos.r_value))
                            protected_stop = floor_to_tick(cand, tick)
                            valid_move = protected_stop < pos.current_stop_price and protected_stop >= current_price

                        if valid_move:
                            headroom = self.config.stops.modification_headroom
                            max_mods = self.config.stops.max_modifications_per_order
                            if pos.stop_modification_count >= (max_mods - headroom):
                                logger.warning(
                                    "Modification headroom exhausted for %s (%d/%d); skipping fee-lock modify",
                                    pos.symbol, pos.stop_modification_count, max_mods,
                                )
                                valid_move = False

                        if valid_move:
                            prev_stop = pos.current_stop_price
                            trigger, limit = calculate_stop_limit_prices(pos.side, protected_stop, self.config.stops, tick)
                            mod_confirmed = False
                            if pos.protective_order_id:
                                try:
                                    mod_ok = self.broker.modify_order(
                                        order_id=pos.protective_order_id,
                                        price=limit,
                                        trigger_price=trigger,
                                    )
                                    if mod_ok:
                                        mod_st = self.broker.get_order_status(pos.protective_order_id)
                                        if mod_st and mod_st.status in (OrderStatus.TRIGGER_PENDING, OrderStatus.OPEN):
                                            mod_confirmed = True
                                            if mod_st.status == OrderStatus.OPEN:
                                                logger.info(
                                                    "Stop order %s for %s triggered (OPEN) into resting limit during modification.",
                                                    pos.protective_order_id,
                                                    pos.symbol,
                                                )
                                        elif mod_st and mod_st.status == OrderStatus.COMPLETE:
                                            # Stop filled during modification
                                            self.journal.log_event(
                                                event_type="STOP_LOSS_HIT",
                                                symbol=pos.symbol,
                                                side=pos.side.value,
                                                data={
                                                    "stop_price": pos.current_stop_price,
                                                    "sl_order_id": pos.protective_order_id,
                                                    "fill_price": mod_st.average_price or pos.current_stop_price,
                                                },
                                            )
                                            pos.phase = PositionPhase.CLOSED
                                            pos.quantity = 0
                                            decisions.append(
                                                StrategyDecision(
                                                    decision=Decision.EXIT,
                                                    symbol=pos.symbol,
                                                    side=pos.side,
                                                    timestamp_ist=now,
                                                    reason_codes=["STOP_LOSS_FILLED_DURING_MODIFICATION"],
                                                    explanation=f"Protective SL order {pos.protective_order_id} filled at broker during modification",
                                                    broker_action="STOP_LOSS_FILLED",
                                                )
                                            )
                                            continue
                                except Exception as m_err:
                                    logger.error("Failed to modify stop order %s for %s: %s", pos.protective_order_id, pos.symbol, m_err)
                            else:
                                mod_confirmed = True

                            if mod_confirmed:
                                pos.current_stop_price = protected_stop
                                pos.fee_lock_applied = True
                                pos.stop_modification_count += 1
                                broker_action = f"MODIFIED_STOP_FEE_LOCK_{protected_stop}"
                                reason_codes = ["PROFIT_PRESERVING_STEP", "FEE_PROTECTED_BREAKEVEN_STEP"]
                                explanation = f"Moved stop to profit-preserving level ({protected_stop:.2f}, +{target_lock_r:.2f}R) at {open_r:.2f}R"
                                self.journal.log_stop_change(
                                    symbol=pos.symbol,
                                    side=pos.side.value,
                                    previous_stop=prev_stop,
                                    new_stop=protected_stop,
                                    reason="PROFIT_PRESERVING_STEP",
                                    r_multiple=round(open_r, 2),
                                    best_favorable_price=pos.best_favorable_price,
                                    modification_number=pos.stop_modification_count,
                                )
                            else:
                                logger.warning("Stop modification unconfirmed by broker for %s; internal stop not moved", pos.symbol)

                    decisions.append(
                        StrategyDecision(
                            decision=Decision.MANAGE,
                            symbol=pos.symbol,
                            side=pos.side,
                            timestamp_ist=now,
                            reason_codes=reason_codes if (target_lock_r is not None and valid_move and mod_confirmed) else [reason_code],
                            explanation=explanation,
                            open_r=round(open_r, 2),
                            best_favorable_price=pos.best_favorable_price,
                            current_stop=pos.current_stop_price,
                            proposed_stop=pos.current_stop_price,
                            broker_action=broker_action,
                        )
                    )
            except Exception as e:
                logger.error("Error managing position %s: %s", pos.symbol, e)

        # Daily P&L must include today's realized fills, estimated charges, and
        # broker-confirmed positions marked to current quotes. Keep this gate
        # ahead of every new-entry path so losses cannot disappear when a
        # position closes or the engine restarts.
        if self._daily_loss_halt_date == session_date:
            return decisions + [
                StrategyDecision(
                    decision=Decision.HALT,
                    timestamp_ist=now,
                    reason_codes=[self.pause_reason or "DAILY_LOSS_LIMIT_BREACHED"],
                    explanation="New entries remain paused for the rest of this trading session.",
                )
            ]

        try:
            broker_orders = self.broker.get_orders()
            broker_trades = self.broker.get_trades()
            broker_positions = self.broker.get_positions()
            risk_positions: list[PositionState] = []
            for position in broker_positions:
                pos_prod = getattr(position, "product", Product.MIS)
                managed_pos = self.state_machine.positions.get(position.symbol)
                is_managed_nrml = (pos_prod == Product.NRML and managed_pos is not None)
                if pos_prod != Product.MIS and not is_managed_nrml:
                    continue
                # Multi-bot isolation: with options enabled this bot only trades NFO contracts.
                # Cash-equity or commodity positions it does not manage belong to the other bots
                # and must not count toward this bot's daily-loss limit or open risk.
                _opt_cfg = getattr(self.config, "options", None)
                if (
                    getattr(_opt_cfg, "enabled", False) is True
                    and managed_pos is None
                    and str(getattr(position, "exchange", "NSE") or "NSE").upper() != "NFO"
                ):
                    continue
                qty = abs(position.quantity)
                if qty <= 0:
                    continue
                pos_side = Side.SELL if position.quantity < 0 else position.side
                pos_exch = getattr(position, "exchange", None) or (managed_pos.exchange if managed_pos else "NSE")
                try:
                    mark = self.broker.get_quote(position.symbol, exchange=pos_exch)
                except TypeError:
                    mark = self.broker.get_quote(position.symbol)
                if not mark.is_fresh or mark.last_price <= 0:
                    raise ValueError(f"Missing or stale mark for {position.symbol}")
                unrealized = (
                    (mark.last_price - position.average_entry) * qty
                    if pos_side == Side.BUY
                    else (position.average_entry - mark.last_price) * qty
                )
                prot_stop = (
                    managed_pos.current_stop_price
                    if (managed_pos and managed_pos.current_stop_price > 0)
                    else position.protective_stop_price
                )
                init_stop = (
                    managed_pos.initial_stop_price
                    if (managed_pos and managed_pos.initial_stop_price > 0)
                    else position.initial_stop_price
                )
                if managed_pos and getattr(managed_pos, "is_option", False):
                    protection = next(
                        (
                            order for order in broker_orders
                            if str(getattr(order, "order_id", "")) == str(managed_pos.protective_order_id)
                        ),
                        None,
                    )
                    # Use a broker-confirmed active stop covering the full position.
                    # Otherwise risk accounting treats the long option as unprotected.
                    prot_stop = verified_option_stop_price(protection, expected_quantity=qty)
                    if prot_stop and (protection.request.symbol != position.symbol
                                      or protection.request.product != pos_prod):
                        prot_stop = 0.0
                risk_positions.append(
                    replace(
                        position,
                        side=pos_side,
                        quantity=qty,
                        current_price=mark.last_price,
                        protective_stop_price=prot_stop,
                        initial_stop_price=init_stop,
                        unrealized_pnl=unrealized,
                        realized_pnl=0.0,
                    )
                )

            filled_positions = list(risk_positions)
            # Count working option entries as portfolio risk and occupied slots
            # until the broker confirms a fill or a terminal order state.
            represented_symbols = {position.symbol for position in risk_positions}
            for pending_option in self.state_machine.positions.values():
                if (
                    not getattr(pending_option, "is_option", False)
                    or pending_option.phase != PositionPhase.ENTERING
                    or pending_option.symbol in represented_symbols
                ):
                    continue
                pending_qty = int(pending_option.requested_quantity or pending_option.quantity or 0)
                pending_entry = float(pending_option.average_entry or 0.0)
                if pending_qty <= 0 or pending_entry <= 0:
                    continue
                risk_positions.append(
                    PositionState(
                        symbol=pending_option.symbol,
                        side=Side.BUY,
                        quantity=pending_qty,
                        average_entry=pending_entry,
                        current_price=pending_entry,
                        product=pending_option.product,
                        exchange=pending_option.exchange,
                        underlying_symbol=pending_option.underlying_symbol,
                        option_type=pending_option.option_type,
                        strike=pending_option.strike,
                        lot_size=pending_option.lot_size,
                        protective_stop_price=pending_option.pending_stop_limit_price,
                        initial_stop_price=pending_option.catastrophic_sl_price,
                    )
                )
                represented_symbols.add(pending_option.symbol)

            session_pnl = build_session_pnl(
                trades=broker_trades,
                orders=broker_orders,
                open_positions=filled_positions,
                session_tag=self.session_tag,
                session_date=session_date,
                costs=self.config.costs,
            )
            self.latest_session_pnl = session_pnl
            margin_info = self.broker.get_margins()
            is_opt_mode = self._is_options_mode()
            active_floor = (
                float(getattr(self.config.options, "min_capital_floor_inr", self.config.limits.min_capital_floor))
                if is_opt_mode
                else float(getattr(self.config.limits, "min_capital_floor", 0.0))
            )
            daily_risk_status = evaluate_portfolio_risk(
                open_positions=risk_positions,
                margin_info=margin_info,
                proposed_trade_risk_rupees=0.0,
                limits_config=self.config.limits,
                risk_config=self.config.risk,
                additional_realized_pnl=session_pnl.realized_pnl,
                estimated_charges=session_pnl.estimated_charges,
                min_capital_floor_override=active_floor,
                is_options_mode=is_opt_mode,
                options_config=self.config.options,
                costs=self.config.costs,
            )
            raw_slots = getattr(daily_risk_status, "effective_max_slots", None)
            effective_max_slots = (
                raw_slots
                if isinstance(raw_slots, int) and not isinstance(raw_slots, bool)
                else self.config.limits.max_symbols
            )
            self._consecutive_pnl_failures = 0
        except Exception as exc:
            self._consecutive_pnl_failures += 1
            if self._consecutive_pnl_failures < 5:
                logger.warning(
                    "Transient P&L accounting error (%d/5): %s. Waiting for next tick.",
                    self._consecutive_pnl_failures,
                    exc,
                )
                return decisions + [
                    StrategyDecision(
                        decision=Decision.WAIT,
                        timestamp_ist=now,
                        reason_codes=["TRANSIENT_ACCOUNTING_WAIT"],
                        explanation=f"Waiting for broker accounting sync (attempt {self._consecutive_pnl_failures}/5): {exc}",
                    )
                ]

            self._daily_loss_halt_date = session_date
            self.is_paused = True
            self.pause_reason = "DAILY_PNL_ACCOUNTING_FAILED"
            self.journal.log_warning(
                severity="CRITICAL",
                code="DAILY_PNL_ACCOUNTING_FAILED",
                message=f"Could not safely calculate today's strategy P&L after 5 attempts: {exc}",
            )
            return decisions + [
                StrategyDecision(
                    decision=Decision.HALT,
                    timestamp_ist=now,
                    reason_codes=["DAILY_PNL_ACCOUNTING_FAILED"],
                    explanation="New entries blocked because daily P&L could not be verified from broker executions and position marks.",
                )
            ]

        opt_daily_breached = (
            self._is_options_mode()
            and self.config.options.daily_loss_limit_inr > 0
            and session_pnl.net_pnl <= -abs(self.config.options.daily_loss_limit_inr)
        )
        pct_daily_breached = daily_risk_status.is_daily_loss_breached
        if opt_daily_breached or pct_daily_breached:
            self._daily_loss_halt_date = session_date
            self.is_paused = True
            self.pause_reason = "DAILY_LOSS_LIMIT_BREACHED"
            has_open = any(
                p.quantity > 0 or p.phase in (PositionPhase.ENTERING, PositionPhase.OPEN_UNPROTECTED, PositionPhase.EXITING)
                for p in self.state_machine.positions.values()
            )
            flatten_msg = ""
            if has_open:
                logger.critical("Daily loss limit breached with open positions! Squaring off immediately.")
                _, flatten_msg = self.reconciler.execute_flatten_sequence()

            breach_msg = (
                f"Options daily net P&L Rs {session_pnl.net_pnl:,.2f} breached hard cap (-Rs {self.config.options.daily_loss_limit_inr:,.2f})"
                if opt_daily_breached
                else daily_risk_status.gate.reason
            )
            self.journal.log_warning(
                severity="CRITICAL",
                code="DAILY_LOSS_LIMIT_BREACHED",
                message=f"{breach_msg}. {flatten_msg}".strip(),
                data={
                    "net_day_pnl": session_pnl.net_pnl,
                    "realized_pnl": session_pnl.realized_pnl,
                    "unrealized_pnl": session_pnl.unrealized_pnl,
                    "estimated_charges": session_pnl.estimated_charges,
                    "trade_count": session_pnl.trade_count,
                },
            )
            return decisions + [
                StrategyDecision(
                    decision=Decision.HALT,
                    timestamp_ist=now,
                    reason_codes=["DAILY_LOSS_LIMIT_BREACHED"],
                    explanation=f"{breach_msg}. {flatten_msg}".strip(),
                    gates=[daily_risk_status.gate],
                    broker_action="DAILY_LOSS_BREACH_FLATTEN" if has_open else "",
                )
            ]

        if getattr(daily_risk_status, "is_capital_below_floor", False) is True:
            return decisions + [
                StrategyDecision(
                    decision=Decision.HALT,
                    timestamp_ist=now,
                    reason_codes=["MIN_CAPITAL_FLOOR_BREACHED"],
                    explanation=daily_risk_status.gate.reason,
                    gates=[daily_risk_status.gate],
                )
            ]

        # Enforce engine pause state: if paused, block all new entries
        if self.is_paused:
            logger.info("Strategy engine is PAUSED (%s). New entries are blocked.", self.pause_reason or "Operator pause")
            if not decisions:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.WAIT,
                        timestamp_ist=now,
                        reason_codes=["ENGINE_PAUSED"],
                        explanation=f"New entries blocked because engine is paused: {self.pause_reason or 'Operator pause'}",
                    )
                )
            return decisions

        # Live mode compliance checks for NEW entries
        if self.config.mode == "live":
            if not self.config.secrets.live_trading_enabled:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.HALT,
                        timestamp_ist=now,
                        reason_codes=["LIVE_TRADING_FLAG_DISABLED"],
                        explanation="Live trading is configured in config.yaml but LIVE_TRADING_ENABLED env var is false",
                    )
                )
                return decisions
            if not self.config.secrets.static_ip_configured:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.HALT,
                        timestamp_ist=now,
                        reason_codes=["STATIC_IP_NOT_CONFIGURED"],
                        explanation="Live trading requires static IP confirmation (effective 1 April 2026)",
                    )
                )
                return decisions
            if not self.config.secrets.sebi_compliance_acknowledged:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.HALT,
                        timestamp_ist=now,
                        reason_codes=["SEBI_COMPLIANCE_NOT_ACKNOWLEDGED"],
                        explanation="SEBI retail algo compliance acknowledgement required for live trading",
                    )
                )
                return decisions

        if session_state == SessionState.SPECIAL_SESSION:
            decisions.append(
                StrategyDecision(
                    decision=Decision.WAIT,
                    timestamp_ist=now,
                    reason_codes=["SPECIAL_SESSION_NO_MIS"],
                    explanation="Special session active (e.g. Muhurat Trading). Intraday MIS trading blocked by policy.",
                )
            )
            return decisions

        if session_state == SessionState.PRE_OPEN:
            decisions.append(
                StrategyDecision(
                    decision=Decision.WAIT,
                    timestamp_ist=now,
                    reason_codes=["PRE_OPEN_SESSION"],
                    explanation="Pre-open session (before 09:15 IST). Observing and validating data.",
                )
            )
            return decisions

        # If already at max simultaneous positions (dynamically scaled by live cash equity), block new entries
        active_managed_count = sum(
            1 for p in self.state_machine.positions.values()
            if p.quantity > 0 or p.phase in (PositionPhase.ENTERING, PositionPhase.OPEN_UNPROTECTED, PositionPhase.EXITING)
        )
        if active_managed_count >= effective_max_slots:
            if not decisions:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.WAIT,
                        timestamp_ist=now,
                        reason_codes=["MAX_POSITIONS_REACHED"],
                        explanation=f"Already holding maximum simultaneous positions ({active_managed_count}/{effective_max_slots})",
                    )
                )
            return decisions

        # Slot-2 Lock Gate: Only allow a 2nd position if Slot 1 is already in profit >= req_r (if req_r > 0)
        active_positions = [
            p for p in self.state_machine.positions.values()
            if p.quantity > 0 or p.phase in (PositionPhase.ENTERING, PositionPhase.OPEN_UNPROTECTED)
        ]
        if len(active_positions) == 1:
            risk_raw = self.config.raw_dict.get("risk_management", {}) if hasattr(self.config, "raw_dict") and isinstance(self.config.raw_dict, dict) else {}
            req_r = float(risk_raw.get("second_slot_requires_slot1_profit_r", 0.0))
            if req_r > 0.0:
                first_pos = active_positions[0]
                mark = self.broker.get_quote(first_pos.symbol)
                curr_px = mark.last_price if (mark and mark.is_fresh and mark.last_price > 0) else first_pos.average_entry
                r_val = first_pos.r_value if first_pos.r_value > 0 else abs(first_pos.average_entry - first_pos.initial_stop_price)
                unrealized_r = 0.0
                if r_val > 0:
                    unrealized_r = (curr_px - first_pos.average_entry) / r_val if first_pos.side == Side.BUY else (first_pos.average_entry - curr_px) / r_val

                if unrealized_r < req_r:
                    decisions.append(
                        StrategyDecision(
                            decision=Decision.WAIT,
                            timestamp_ist=now,
                            reason_codes=["SECOND_SLOT_LOCKED_UNTIL_0.5R", "SECOND_SLOT_LOCKED_UNTIL_PROFIT"],
                            explanation=f"Slot 2 locked: Active position in {first_pos.symbol} has unrealized R of {unrealized_r:.2f}R (requires >= {req_r:.2f}R)",
                        )
                    )
                    return decisions

        # -------------------------------------------------------------
        # STEP 6: Opening Range Period Check (09:15 - 09:30)
        # -------------------------------------------------------------
        if self.scheduler.is_opening_range_period(now):
            # In opening range build phase - update ranges
            session_date = (now if now.tzinfo else now.replace(tzinfo=IST)).astimezone(IST).date()
            for sym in symbols:
                candles_0915_0930 = self.broker.get_historical(sym, "5minute", hist_from_5m, now)
                self.opening_ranges[sym] = build_opening_range(sym, candles_0915_0930, session_date=session_date)

            return [
                StrategyDecision(
                    decision=Decision.WAIT,
                    timestamp_ist=now,
                    reason_codes=["BUILDING_OPENING_RANGE"],
                    explanation="Building first-15-minute opening range (09:15 - 09:30 IST). No entries permitted.",
                )
            ]

        # Check if outside entry window (e.g. after entry cutoff)
        if not self.scheduler.can_enter(now):
            if not decisions:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.WAIT,
                        timestamp_ist=now,
                        reason_codes=["OUTSIDE_ENTRY_WINDOW"],
                        explanation=f"Entry window closed ({self.config.schedule.entry_cutoff} IST cutoff passed). Managing existing exposure only.",
                    )
                )
            return decisions

        # -------------------------------------------------------------
        # STEP 4: Market Regime Filter Gate & Pre-Warming
        # -------------------------------------------------------------
        # 1. Pre-warm historical candles for benchmark and eligible symbols FIRST
        bench_candles = self.broker.get_historical(self.config.regime.benchmark_symbol, "5minute", hist_from_5m, now)

        stock_candles_map: dict[str, list[Candle]] = {}
        inst_map: dict[str, InstrumentInfo] = {}
        session_date = (now if now.tzinfo else now.replace(tzinfo=IST)).astimezone(IST).date()
        for sym in symbols:
            # Skip if already open or in flight (either direct equity symbol or option on this underlying)
            if any(
                (p.symbol == sym or getattr(p, "underlying_symbol", "") == sym)
                and (p.quantity > 0 or p.phase in (PositionPhase.ENTERING, PositionPhase.OPEN_UNPROTECTED, PositionPhase.EXITING))
                for p in self.state_machine.positions.values()
            ):
                continue
            inst_map[sym] = self.broker.get_instrument_info(sym)
            s_candles = self.broker.get_historical(sym, "5minute", hist_from_5m, now)
            stock_candles_map[sym] = s_candles
            # Pre-build/cache opening range so late starts (e.g. 09:50 IST) reconstruct immediately
            if sym not in self.opening_ranges or not self.opening_ranges[sym].is_complete:
                self.opening_ranges[sym] = build_opening_range(sym, s_candles, session_date=session_date)

        # 2. Batch-fetch quotes IMMEDIATELY AFTER historical pre-warm so quotes are ultra-fresh (< 0.2s old)
        all_symbols_to_quote = [self.config.regime.benchmark_symbol] + [s for s in symbols if s != self.config.regime.benchmark_symbol]
        batch_quotes: dict[str, Quote] = {}
        try:
            res = self.broker.get_quotes_batch(all_symbols_to_quote)
            if type(res) is dict:
                batch_quotes = res
        except Exception as bqe:
            logger.warning("Batch quote fetch failed; falling back to individual quotes: %s", bqe)

        bench_quote = batch_quotes.get(self.config.regime.benchmark_symbol) or self.broker.get_quote(self.config.regime.benchmark_symbol)
        regime_eval = evaluate_market_regime(bench_candles, self.config.regime, bench_quote)
        self.latest_regime_eval = regime_eval

        if regime_eval.regime == MarketRegime.NEUTRAL:
            if not decisions:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.WAIT,
                        timestamp_ist=now,
                        reason_codes=["REGIME_NEUTRAL_OR_MIXED"],
                        explanation=f"Broad-market regime is neutral: {regime_eval.gate.reason}",
                        gates=[regime_eval.gate],
                    )
                )
            return decisions

        # -------------------------------------------------------------
        # STEP 5, 7, 8: Candidate Signal Evaluation & Sizing
        # -------------------------------------------------------------
        qualified_candidates = []
        evaluated_signals = {}

        core_list = set()
        core_mult = 1.35
        if hasattr(self.config, "raw_dict") and isinstance(self.config.raw_dict, dict):
            radar_cfg = self.config.raw_dict.get("radar", {})
            core_list = set(radar_cfg.get("core_watchlist", []))
            core_mult = float(radar_cfg.get("core_conviction_multiplier", 1.35))

        for sym in symbols:
            # Skip if already open or in flight (either direct equity symbol or option on this underlying)
            if any(
                (p.symbol == sym or getattr(p, "underlying_symbol", "") == sym)
                and (p.quantity > 0 or p.phase in (PositionPhase.ENTERING, PositionPhase.OPEN_UNPROTECTED, PositionPhase.EXITING))
                for p in self.state_machine.positions.values()
            ):
                continue

            inst = inst_map.get(sym)
            if inst is None or (inst.upper_circuit <= 0.0 and inst.lower_circuit <= 0.0):
                inst = self.broker.get_instrument_info(sym)
                inst_map[sym] = inst
            quote = batch_quotes.get(sym) or self.broker.get_quote(sym)
            stock_candles = stock_candles_map.get(sym) or self.broker.get_historical(sym, "5minute", hist_from_5m, now)

            # Build/retrieve opening range
            or_range = self.opening_ranges.get(sym)
            if or_range is None or not or_range.is_complete:
                or_range = build_opening_range(sym, stock_candles, session_date=session_date)
                self.opening_ranges[sym] = or_range

            is_core = (sym in core_list) if core_list else True
            sig = evaluate_signal(
                symbol=sym,
                stock_candles_5m=stock_candles,
                benchmark_candles_5m=bench_candles,
                opening_range=or_range,
                market_regime=regime_eval.regime,
                instrument=inst,
                quote=quote,
                config=self.config.signal,
                is_entry_window=True,
                is_core_symbol=is_core,
            )
            eval_candles = stock_candles

            # Late-Start First-Scan Catch-Up Evaluation:
            # If the engine started late (e.g., 09:50 IST) and the latest bar is WAIT, scan earlier
            # post-OR bars of today once per session (only after fresh quote & complete OR) to catch valid breakouts.
            if (
                sym not in self._late_start_catchup_done
                and quote is not None
                and getattr(quote, "is_fresh", False)
                and or_range is not None
                and or_range.is_complete
            ):
                self._late_start_catchup_done.add(sym)
                now_ist_time = self._ensure_ist(now).time()
                if sig.decision == Decision.WAIT and now_ist_time >= time(9, 40):
                    comp_c = [c for c in stock_candles if c.is_complete] or stock_candles
                    if len(comp_c) >= 2:
                        last_invalid_decision = None
                        for idx in range(len(comp_c) - 2, -1, -1):
                            cand_bar = comp_c[idx]
                            cand_ts = self._ensure_ist(cand_bar.timestamp)
                            if cand_ts.date() != session_date or cand_ts.time() < time(9, 30):
                                break
                            sub_stock = comp_c[: idx + 1]
                            sub_bench = [bc for bc in bench_candles if self._ensure_ist(bc.timestamp) <= cand_ts] or bench_candles
                            catchup_q = (
                                replace(quote, timestamp=cand_ts)
                                if (
                                    quote is not None
                                    and quote.timestamp is not None
                                    and datetime.now(IST).date() != self._ensure_ist(quote.timestamp).date()
                                )
                                else quote
                            )
                            catchup_sig = evaluate_signal(
                                symbol=sym,
                                stock_candles_5m=sub_stock,
                                benchmark_candles_5m=sub_bench,
                                opening_range=or_range,
                                market_regime=regime_eval.regime,
                                instrument=inst,
                                quote=catchup_q,
                                config=self.config.signal,
                                is_entry_window=True,
                                is_core_symbol=is_core,
                            )
                            if catchup_sig.decision in (Decision.PROPOSED_LONG, Decision.PROPOSED_SHORT):
                                c_tick = inst.tick_size if inst and inst.tick_size > 0 else 0.05
                                slip_cfg = getattr(getattr(self.config, "entry", None), "max_slippage_pct", 0.15)
                                slip_pct = (slip_cfg / 100.0) if slip_cfg >= 0.01 else (slip_cfg if slip_cfg > 0 else 0.0015)
                                c_side = catchup_sig.side
                                c_price = catchup_sig.signal_price
                                if c_side == Side.BUY:
                                    c_entry = min(round_to_tick(c_price + c_tick, c_tick), round_to_tick(c_price * (1.0 + slip_pct), c_tick))
                                else:
                                    c_entry = max(round_to_tick(c_price - c_tick, c_tick), round_to_tick(c_price * (1.0 - slip_pct), c_tick))
                                c_atr_series = compute_atr(
                                    [c.high for c in sub_stock],
                                    [c.low for c in sub_stock],
                                    [c.close for c in sub_stock],
                                    period=self.config.stops.initial_atr_period,
                                )
                                c_atr = c_atr_series[-1] if c_atr_series else (c_entry * 0.01)
                                lb_bars = getattr(self.config.stops, "swing_lookback_bars", 5)
                                lb_c = sub_stock[-lb_bars:] if len(sub_stock) >= lb_bars else sub_stock
                                c_stop = calculate_initial_stop(
                                    side=c_side,
                                    entry_price=c_entry,
                                    signal_low=min(c.low for c in lb_c),
                                    signal_high=max(c.high for c in lb_c),
                                    atr_value=c_atr,
                                    config=self.config.stops,
                                    tick_size=c_tick,
                                )
                                c_target = calculate_target_price(
                                    side=c_side,
                                    entry_price=c_entry,
                                    initial_stop=c_stop,
                                    target_r=self.config.stops.target_r,
                                    tick_size=c_tick,
                                )
                                late_val = validate_late_start_signal(
                                    symbol=sym,
                                    side=c_side,
                                    signal_price=c_price,
                                    initial_stop=c_stop,
                                    target_price=c_target,
                                    or_high=or_range.high if or_range else 0.0,
                                    or_low=or_range.low if or_range else 0.0,
                                    trigger_bar_timestamp=cand_ts,
                                    subsequent_candles=stock_candles,
                                    quote=quote,
                                    now_ist=now,
                                    entry_start_hhmm=self.config.schedule.entry_start,
                                    entry_cutoff_hhmm=self.config.schedule.entry_cutoff,
                                    max_price_drift_pct=slip_pct,
                                )
                                if late_val.is_valid:
                                    eval_candles = sub_stock
                                    live_px = float(quote.last_price) if quote and getattr(quote, "last_price", 0.0) > 0 else catchup_sig.signal_price
                                    sig = replace(catchup_sig, signal_price=live_px, is_catchup_signal=True)
                                    last_invalid_decision = None
                                    break
                                else:
                                    last_invalid_decision = StrategyDecision(
                                        decision=Decision.WAIT,
                                        symbol=sym,
                                        side=c_side,
                                        timestamp_ist=now,
                                        reason_codes=[late_val.reason_code, "STALE_SIGNAL_SKIPPED"],
                                        explanation=late_val.explanation,
                                    )
                        if last_invalid_decision is not None and sig.decision not in (Decision.PROPOSED_LONG, Decision.PROPOSED_SHORT):
                            decisions.append(last_invalid_decision)

            evaluated_signals[sym] = (sig, inst, eval_candles, quote)
            if sig.decision in (Decision.PROPOSED_LONG, Decision.PROPOSED_SHORT):
                qualified_candidates.append(sym)

        if not qualified_candidates:
            # No symbol passed all signal gates
            reasons = [f"{s}: {evaluated_signals[s][0].explanation}" for s in evaluated_signals]
            if not decisions:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.WAIT,
                        timestamp_ist=now,
                        reason_codes=["NO_QUALIFYING_CANDIDATES"],
                        explanation="; ".join(reasons) if reasons else "Watchlist empty or no signals",
                    )
                )
            return decisions

        # Rank qualified candidates by Conviction Score: (|RS| * 100 * relative_volume) / max(spread_bps, 1.0)

        def compute_conviction(sym_name: str) -> float:
            sig_item, _, _, quote_item = evaluated_signals[sym_name]
            bid = getattr(quote_item, "bid", 0.0) if quote_item else 0.0
            ask = getattr(quote_item, "ask", 0.0) if quote_item else 0.0
            bid_val = float(bid) if isinstance(bid, (int, float)) and not isinstance(bid, bool) else 0.0
            ask_val = float(ask) if isinstance(ask, (int, float)) and not isinstance(ask, bool) else 0.0
            mid = (bid_val + ask_val) / 2.0 if (bid_val > 0 and ask_val > 0) else 0.0
            spread_bps = ((ask_val - bid_val) / mid) * 10000.0 if mid > 0 else 1.0
            spread_floor = max(spread_bps, 1.0)
            raw_rs = getattr(sig_item, "relative_strength", 0.0) if sig_item else 0.0
            rs = float(raw_rs) if isinstance(raw_rs, (int, float)) and not isinstance(raw_rs, bool) else 0.0
            raw_rvol = getattr(sig_item, "relative_volume", 1.0) if sig_item else 1.0
            rvol = float(raw_rvol) if isinstance(raw_rvol, (int, float)) and not isinstance(raw_rvol, bool) else 1.0
            score = (abs(rs) * 100.0 * rvol) / spread_floor
            if sym_name in core_list:
                score *= core_mult
            return score

        qualified_candidates.sort(key=compute_conviction, reverse=True)

        # Completed-bar deduplication: at most 1 entry per 5-minute candle
        if self._last_entry_bar_timestamp is not None:
            def _latest_completed_ts(c_list: list[Candle]):
                comp = [c for c in c_list if c.is_complete] or c_list
                return comp[-1].timestamp if comp else None

            qualified_candidates = [
                sym for sym in qualified_candidates
                if not (
                    evaluated_signals.get(sym)
                    and len(evaluated_signals[sym]) > 2
                    and evaluated_signals[sym][2]
                    and _latest_completed_ts(evaluated_signals[sym][2]) == self._last_entry_bar_timestamp
                )
            ]

        max_new = 1
        if hasattr(self.config, "raw_dict") and isinstance(self.config.raw_dict, dict):
            max_new = int(self.config.raw_dict.get("risk_management", {}).get("max_new_entries_per_bar", 1))

        # Sizing and Risk for qualified candidates
        num_qualified = len(qualified_candidates)
        entries_submitted = 0

        for sym in qualified_candidates:
            if entries_submitted >= max_new:
                break
            if len(risk_positions) >= effective_max_slots:
                break
            sig, inst, stock_candles, quote = evaluated_signals[sym]
            completed_stock_candles = [c for c in stock_candles if c.is_complete] or stock_candles
            if self._last_entry_bar_timestamp is not None and completed_stock_candles and completed_stock_candles[-1].timestamp == self._last_entry_bar_timestamp:
                logger.debug("Bar %s already has an entry taken for %s. Skipping.", self._last_entry_bar_timestamp, sym)
                continue
            sig_price = sig.signal_price
            side = sig.side

            # Compute marketable limit entry price up-front before sizing & stops
            tick = inst.tick_size if inst and inst.tick_size > 0 else 0.05
            slip_cfg = getattr(getattr(self.config, "entry", None), "max_slippage_pct", 0.15)
            slip_pct = (slip_cfg / 100.0) if slip_cfg >= 0.01 else (slip_cfg if slip_cfg > 0 else 0.0015)

            if side == Side.BUY:
                cand_price = round_to_tick(sig_price + tick, tick_size=tick)
                cap_price = round_to_tick(sig_price * (1.0 + slip_pct), tick_size=tick)
                marketable_entry_price = min(cand_price, cap_price)
                if inst and inst.upper_circuit > 0:
                    marketable_entry_price = min(marketable_entry_price, round_to_tick(inst.upper_circuit, tick_size=tick))
            else:
                cand_price = round_to_tick(sig_price - tick, tick_size=tick)
                cap_price = round_to_tick(sig_price * (1.0 - slip_pct), tick_size=tick)
                marketable_entry_price = max(cand_price, cap_price)
                if inst and inst.lower_circuit > 0:
                    marketable_entry_price = max(marketable_entry_price, round_to_tick(inst.lower_circuit, tick_size=tick))
            entry_price = marketable_entry_price

            # Reject entry if live ask/bid has already gapped past cap_price
            if side == Side.BUY and quote and quote.ask > cap_price:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.WAIT,
                        symbol=sym,
                        side=side,
                        timestamp_ist=now,
                        reason_codes=["ENTRY_SLIPPAGE_EXCEEDED"],
                        explanation=f"Live ask {quote.ask:.2f} exceeded max entry cap {cap_price:.2f} (slippage > {slip_pct*100:.2f}%)",
                    )
                )
                continue
            if side == Side.SELL and quote and quote.bid > 0 and quote.bid < cap_price:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.WAIT,
                        symbol=sym,
                        side=side,
                        timestamp_ist=now,
                        reason_codes=["ENTRY_SLIPPAGE_EXCEEDED"],
                        explanation=f"Live bid {quote.bid:.2f} fell below min entry floor {cap_price:.2f} (slippage > {slip_pct*100:.2f}%)",
                    )
                )
                continue

            # Calculate ATR for initial stop (strictly on completed bars)
            atr_series = compute_atr(
                [c.high for c in completed_stock_candles],
                [c.low for c in completed_stock_candles],
                [c.close for c in completed_stock_candles],
                period=self.config.stops.initial_atr_period,
            )
            atr_val = atr_series[-1] if atr_series else (entry_price * 0.01)

            # Structural initial stop (true 5-bar structural swing anchor on completed bars)
            lookback_bars = getattr(self.config.stops, "swing_lookback_bars", 5)
            lookback_candles = completed_stock_candles[-lookback_bars:] if len(completed_stock_candles) >= lookback_bars else completed_stock_candles
            swing_low_5 = min(c.low for c in lookback_candles) if lookback_candles else completed_stock_candles[-1].low
            swing_high_5 = max(c.high for c in lookback_candles) if lookback_candles else completed_stock_candles[-1].high
            initial_stop = calculate_initial_stop(
                side=side,
                entry_price=entry_price,
                signal_low=swing_low_5,
                signal_high=swing_high_5,
                atr_value=atr_val,
                config=self.config.stops,
                tick_size=inst.tick_size,
            )

            # Gate 9 Stop-width bounds: 0.45% <= R% <= 0.90% (or up to 0.90% * 1.35 on validated late-start catch-up signals)
            min_stop_pct = getattr(self.config.signal, "min_stop_distance_pct", 0.0045)
            max_stop_pct = getattr(self.config.signal, "max_stop_distance_pct", 0.0090)
            is_catchup = bool(getattr(sig, "is_catchup_signal", False))
            effective_max_stop = max_stop_pct * 1.35 if is_catchup else max_stop_pct
            stop_dist_pct = abs(entry_price - initial_stop) / entry_price if entry_price > 0 else 0.0
            if stop_dist_pct < min_stop_pct or stop_dist_pct > effective_max_stop:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.WAIT,
                        symbol=sym,
                        timestamp_ist=now,
                        reason_codes=["STOP_WIDTH_OUT_OF_BOUNDS"],
                        explanation=f"Stop width {stop_dist_pct*100:.2f}% is outside allowed bounds [{min_stop_pct*100:.2f}%, {effective_max_stop*100:.2f}%]",
                    )
                )
                continue

            # Late-Start & Stale-Signal Validity Gate:
            # If the trigger bar closed more than 5 minutes before `now` and wasn't already catch-up validated,
            # validate that price is still within drift limits, stop-loss was not hit, and target was not hit.
            if completed_stock_candles and not is_catchup:
                trig_bar = completed_stock_candles[-1]
                trig_ts = self._ensure_ist(trig_bar.timestamp)
                bar_close_ts = trig_ts + timedelta(minutes=5)
                if (now - bar_close_ts).total_seconds() > 300.0:
                    cand_target = calculate_target_price(
                        side=side,
                        entry_price=entry_price,
                        initial_stop=initial_stop,
                        target_r=self.config.stops.target_r,
                        tick_size=tick,
                    )
                    or_obj = self.opening_ranges.get(sym)
                    late_val = validate_late_start_signal(
                        symbol=sym,
                        side=side,
                        signal_price=sig_price,
                        initial_stop=initial_stop,
                        target_price=cand_target,
                        or_high=or_obj.high if or_obj else 0.0,
                        or_low=or_obj.low if or_obj else 0.0,
                        trigger_bar_timestamp=trig_ts,
                        subsequent_candles=stock_candles_map.get(sym) or stock_candles,
                        quote=quote,
                        now_ist=now,
                        entry_start_hhmm=self.config.schedule.entry_start,
                        entry_cutoff_hhmm=self.config.schedule.entry_cutoff,
                        max_price_drift_pct=slip_pct,
                    )
                    if not late_val.is_valid:
                        decisions.append(
                            StrategyDecision(
                                decision=Decision.WAIT,
                                symbol=sym,
                                side=side,
                                timestamp_ist=now,
                                reason_codes=[late_val.reason_code, "STALE_SIGNAL_SKIPPED"],
                                explanation=late_val.explanation,
                            )
                        )
                        continue

            # ── OPTIONS EXECUTION ROUTE (NFO NRML + Live Depth Liquidity Selector + Hybrid Spot Exits) ──
            if self._is_options_mode():
                try:
                    opt_ok = self._submit_option_entry(
                        sym=sym,
                        side=side,
                        sig=sig,
                        entry_price=entry_price,
                        initial_stop=initial_stop,
                        atr_val=atr_val,
                        spot_tick=tick,
                        session_date=session_date,
                        now=now,
                        margin_info=margin_info,
                        session_pnl=session_pnl,
                        broker_orders=broker_orders,
                        broker_positions=broker_positions,
                        risk_positions=risk_positions,
                        completed_stock_candles=completed_stock_candles,
                        decisions=decisions,
                    )
                    if self.is_paused:
                        break
                    if opt_ok:
                        entries_submitted += 1
                        if entries_submitted >= max_new:
                            break
                except Exception as opt_exc:
                    self.is_paused = True
                    self.pause_reason = "OPTION_ORDER_PLACEMENT_EXCEPTION"
                    logger.error("Failed option entry for %s: %s", sym, opt_exc)
                    decisions.append(
                        StrategyDecision(
                            decision=Decision.HALT,
                            symbol=sym,
                            side=side,
                            timestamp_ist=now,
                            reason_codes=["OPTION_ORDER_PLACEMENT_EXCEPTION"],
                            explanation=f"Option order placement failed: {opt_exc}",
                        )
                    )
                    break
                continue

            # Estimate order margin from broker
            dummy_req = OrderRequest(
                symbol=sym,
                side=side,
                quantity=100,
                price=entry_price,
                product=Product.MIS,
                order_type=OrderType.LIMIT,
            )
            order_margin_est = self.broker.estimate_order_margin(dummy_req)

            # Sizing calculation
            sizing = size_position(
                symbol=sym,
                side=side,
                entry_price=entry_price,
                stop_price=initial_stop,
                num_qualified_symbols=num_qualified,
                margin_info=margin_info,
                instrument=inst,
                limits_config=self.config.limits,
                risk_config=self.config.risk,
                order_margin_estimate=order_margin_est,
                max_slots_override=effective_max_slots,
            )

            if not sizing.is_valid or sizing.quantity <= 0:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.WAIT,
                        symbol=sym,
                        side=side,
                        timestamp_ist=now,
                        reason_codes=[sizing.rejection_code or "SIZING_REJECTED"],
                        explanation=f"Sizing rejected for {sym}: {sizing.rejection_reason}",
                        gates=[sizing.gate],
                    )
                )
                continue

            # Portfolio Risk Gate
            risk_status = evaluate_portfolio_risk(
                open_positions=risk_positions,
                margin_info=margin_info,
                proposed_trade_risk_rupees=sizing.trade_risk_rupees,
                limits_config=self.config.limits,
                risk_config=self.config.risk,
                additional_realized_pnl=session_pnl.realized_pnl,
                estimated_charges=session_pnl.estimated_charges,
                effective_max_slots=effective_max_slots,
                min_capital_floor_override=active_floor,
            )

            if not risk_status.can_open_new_trade:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.WAIT,
                        symbol=sym,
                        side=side,
                        timestamp_ist=now,
                        reason_codes=["PORTFOLIO_RISK_LIMIT_BREACHED"],
                        explanation=f"Portfolio risk check failed: {risk_status.gate.reason}",
                        gates=[risk_status.gate],
                    )
                )
                continue

            # -------------------------------------------------------------
            # STEP 9 & 10: Proposal Ready & Execution
            # -------------------------------------------------------------
            tag = make_broker_tag(self.session_tag, sym, f"E{now.strftime('%H%M')}")
            broker_action = "PLACE_ENTRY_AND_PROTECTION"

            # Duplicate-start / Order-book idempotency check before placing entry order:
            # Verify no active entry order or existing MIS position is already on the broker for `sym`
            dup_orders = [
                o for o in broker_orders
                if getattr(o, "request", None)
                and o.request.symbol == sym
                and (
                    (o.status in (OrderStatus.OPEN, OrderStatus.TRIGGER_PENDING, OrderStatus.PENDING) and o.request.order_type == OrderType.LIMIT)
                    or (o.request.tag == tag and o.status in (OrderStatus.OPEN, OrderStatus.TRIGGER_PENDING, OrderStatus.PENDING, OrderStatus.COMPLETE))
                )
            ]
            dup_positions = [
                p for p in broker_positions
                if p.symbol == sym and getattr(p, "product", Product.MIS) == Product.MIS and abs(p.quantity) > 0
            ]
            if dup_orders or dup_positions:
                decisions.append(
                    StrategyDecision(
                        decision=Decision.WAIT,
                        symbol=sym,
                        side=side,
                        timestamp_ist=now,
                        reason_codes=["DUPLICATE_ORDER_PREVENTED"],
                        explanation=f"Skipped duplicate entry for {sym}: active order or MIS position already exists in broker order book",
                    )
                )
                continue

            entry_req = OrderRequest(
                symbol=sym,
                side=side,
                quantity=sizing.quantity,
                product=Product.MIS,
                order_type=OrderType.LIMIT,
                price=marketable_entry_price,
                tag=tag,
                strategy_id=self.session_tag,
            )

            try:
                entry_order_id = self.broker.place_order(entry_req)
                entry_state = self.broker.get_order_status(entry_order_id)
                if entry_state and entry_state.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED, OrderStatus.ERROR):
                    self._last_entry_bar_timestamp = None
                    rej_msg = getattr(entry_state, "rejection_reason", None) or getattr(entry_state, "status_message", "Order rejected")
                    self.journal.log_warning(
                        severity="ERROR",
                        code="ENTRY_ORDER_REJECTED",
                        message=f"Entry order {entry_order_id} for {sym} was {entry_state.status.value}: {rej_msg}",
                    )
                    decisions.append(
                        StrategyDecision(
                            decision=Decision.WAIT,
                            symbol=sym,
                            side=side,
                            timestamp_ist=now,
                            reason_codes=["ENTRY_REJECTED"],
                            explanation=f"Entry order {entry_order_id} {entry_state.status.value}: {rej_msg}",
                        )
                    )
                    continue

                managed = self.state_machine.get_or_create_position(sym)
                managed.side = side
                managed.entry_order_id = entry_order_id
                managed.strategy_tag = tag
                managed.entry_timestamp = now
                managed.requested_quantity = sizing.quantity
                managed.initial_stop_price = initial_stop
                managed.current_stop_price = initial_stop
                managed.protective_order_id = ""
                managed.exit_order_id = ""
                managed.fee_lock_applied = False
                managed.trail_activated = False
                managed.stop_modification_count = 0
                managed.target_price = calculate_target_price(
                    side=side,
                    entry_price=marketable_entry_price,
                    initial_stop=initial_stop,
                    target_r=self.config.stops.target_r,
                    tick_size=inst.tick_size,
                )

                # Record bar timestamp deduplication (using completed signal bar)
                self._last_entry_bar_timestamp = completed_stock_candles[-1].timestamp if completed_stock_candles else now

                entry_filled_qty = getattr(entry_state, "filled_quantity", 0)
                is_filled_qty_positive = isinstance(entry_filled_qty, (int, float)) and entry_filled_qty > 0
                is_complete = getattr(entry_state, "status", None) == OrderStatus.COMPLETE

                if entry_state and (is_complete or is_filled_qty_positive):
                    current_fill_qty = int(getattr(entry_state, "filled_quantity", 0) or 0)
                    if current_fill_qty <= 0:
                        managed.quantity = 0
                        managed.phase = PositionPhase.FLAT
                        continue

                    entry_avg_px = getattr(entry_state, "average_price", 0.0)
                    is_avg_px_positive = isinstance(entry_avg_px, (int, float)) and entry_avg_px > 0
                    actual_entry = float(entry_avg_px) if is_avg_px_positive else marketable_entry_price
                    managed.quantity = current_fill_qty
                    managed.average_entry = actual_entry
                    managed.best_favorable_price = actual_entry
                    managed.r_value = abs(actual_entry - initial_stop)
                    managed.target_price = calculate_target_price(
                        side=side,
                        entry_price=actual_entry,
                        initial_stop=initial_stop,
                        target_r=self.config.stops.target_r,
                        tick_size=inst.tick_size,
                    )

                    exit_side = Side.SELL if side == Side.BUY else Side.BUY
                    trigger, limit = calculate_stop_limit_prices(
                        side,
                        initial_stop,
                        self.config.stops,
                        inst.tick_size,
                        lower_circuit=inst.lower_circuit if inst else 0.0,
                        upper_circuit=inst.upper_circuit if inst else 0.0,
                    )

                    # On partial fill, cancel the unfilled remainder and wait for terminal confirmation FIRST
                    if not is_complete:
                        try:
                            self.broker.cancel_order(entry_order_id)
                        except Exception as cancel_err:
                            logger.warning("Failed to cancel remaining entry for %s: %s", sym, cancel_err)
                        term_state = self._confirm_order_terminal(entry_order_id, timeout_sec=0.5)
                        if term_state:
                            term_filled_qty = int(getattr(term_state, "filled_quantity", 0) or 0)
                            if term_filled_qty > 0:
                                current_fill_qty = term_filled_qty
                                managed.quantity = term_filled_qty
                                if term_state.average_price > 0:
                                    managed.average_entry = term_state.average_price
                            entry_state = term_state
                        else:
                            logger.warning("Entry order %s remainder cancel timed out; proceeding to verify protection", entry_order_id)

                    confirmed_fill_qty = int(getattr(entry_state, "filled_quantity", 0) or current_fill_qty or 0)
                    if confirmed_fill_qty <= 0:
                        managed.quantity = 0
                        managed.phase = PositionPhase.FLAT
                        continue

                    # Place protective stop once for confirmed filled quantity
                    sl_req = OrderRequest(
                        symbol=sym,
                        side=exit_side,
                        quantity=confirmed_fill_qty,
                        product=Product.MIS,
                        order_type=OrderType.SL,
                        price=limit,
                        trigger_price=trigger,
                        tag=make_broker_tag(self.session_tag, sym, "SL"),
                        strategy_id=self.session_tag,
                    )
                    sl_order_id = ""
                    try:
                        sl_order_id = self.broker.place_order(sl_req)
                        managed.protective_order_id = sl_order_id
                    except Exception as sl_err:
                        logger.error("Failed to place protective stop for %s: %s", sym, sl_err)

                    # Reconcile confirmed fill quantity against live broker positions (strictly verify, no max() absorption)
                    actual_qty = confirmed_fill_qty
                    try:
                        fresh_pos = [p for p in self.broker.get_positions() if p.symbol == sym and getattr(p, "product", Product.MIS) == Product.MIS]
                        if fresh_pos:
                            broker_net_qty = abs(fresh_pos[0].quantity)
                            if broker_net_qty > 0 and broker_net_qty != confirmed_fill_qty:
                                logger.critical(
                                    "EMERGENCY: Broker MIS position (%d) != confirmed fill quantity (%d) for %s! Halting for manual reconciliation.",
                                    broker_net_qty, confirmed_fill_qty, sym,
                                )
                                self.journal.log_warning(
                                    severity="EMERGENCY",
                                    code="POSITION_QTY_DISAGREEMENT",
                                    message=f"Broker MIS position {broker_net_qty} does not match fill {confirmed_fill_qty} for {sym}",
                                    data={"broker_qty": broker_net_qty, "fill_qty": confirmed_fill_qty},
                                )
                                self.is_paused = True
                                self.pause_reason = f"QTY_MISMATCH_{sym}"
                                managed.phase = PositionPhase.ERROR
                                continue
                    except Exception as pe:
                        logger.warning("Error fetching broker positions for %s fill reconciliation: %s", sym, pe)

                    entry_avg_px = getattr(entry_state, "average_price", 0.0)
                    is_avg_px_positive = isinstance(entry_avg_px, (int, float)) and entry_avg_px > 0
                    actual_entry = float(entry_avg_px) if is_avg_px_positive else marketable_entry_price
                    managed.quantity = actual_qty
                    managed.average_entry = actual_entry
                    managed.best_favorable_price = actual_entry
                    managed.r_value = abs(actual_entry - initial_stop)
                    managed.target_price = calculate_target_price(
                        side=side,
                        entry_price=actual_entry,
                        initial_stop=initial_stop,
                        target_r=self.config.stops.target_r,
                        tick_size=inst.tick_size,
                    )

                    # Verify protective stop is active and matching confirmed fill quantity
                    sl_confirmed = False
                    if managed.protective_order_id:
                        try:
                            sl_confirmed = self._confirm_protective_sl(managed.protective_order_id, actual_qty, timeout_sec=2.0)
                            if sl_confirmed:
                                managed.phase = PositionPhase.OPEN_PROTECTED
                                managed.entry_timestamp = managed.entry_timestamp or now
                                managed.initial_stop_price = initial_stop
                                try:
                                    self.trade_logger.record_entry(
                                        symbol=sym,
                                        side=side,
                                        quantity=actual_qty,
                                        price=actual_entry,
                                        order_id=entry_order_id,
                                        trade_id=entry_order_id,
                                        timestamp=now,
                                        initial_stop=initial_stop,
                                        target_price=managed.target_price,
                                        risk_rupees=getattr(managed, "r_value", 0.0) * actual_qty,
                                        tag=getattr(managed, "strategy_tag", self.session_tag),
                                    )
                                except Exception as log_err:
                                    logger.error("Error logging immediate entry to trade_logger: %s", log_err)
                            else:
                                logger.error("Stop order %s in unconfirmed state: %s", managed.protective_order_id, getattr(self.broker.get_order_status(managed.protective_order_id), 'status', None))
                        except Exception as ce:
                            logger.error("Failed to verify stop status for %s: %s", sym, ce)

                    if not sl_confirmed:
                        self._last_entry_bar_timestamp = None
                        # Recovery path: liquidate filled position immediately to prevent naked risk
                        logger.critical("EMERGENCY: Protective stop placement failed/unconfirmed for %s! Liquidating immediately.", sym)
                        self.journal.log_warning(
                            severity="EMERGENCY",
                            code="PROTECTIVE_STOP_UNCONFIRMED",
                            message=f"Protective stop for {sym} failed or unconfirmed. Executing immediate market liquidation.",
                        )
                        try:
                            flat_req = self._create_exit_order_request(
                                symbol=sym,
                                side=exit_side,
                                quantity=actual_qty,
                                tag=make_broker_tag(self.session_tag, sym, "FLT"),
                                current_price=actual_entry,
                            )
                            emer_flat_id = self.broker.place_order(flat_req)
                            managed.exit_order_id = emer_flat_id
                            managed.phase = PositionPhase.EXITING
                        except Exception as flat_err:
                            logger.critical("FATAL: Emergency liquidation order failed for %s: %s", sym, flat_err)
                            managed.phase = PositionPhase.ERROR
                        self.is_paused = True
                        self.pause_reason = f"PROTECTIVE_STOP_FAILED_{sym}"
                        continue

                    risk_positions.append(
                        PositionState(
                            symbol=sym,
                            side=side,
                            quantity=actual_qty,
                            average_entry=actual_entry,
                            current_price=actual_entry,
                            protective_stop_price=initial_stop,
                            initial_stop_price=initial_stop,
                            is_protected=True,
                            strategy_tag=tag,
                        )
                    )

                    self.journal.log_event(
                        event_type="ENTRY_AND_PROTECTION_PLACED",
                        symbol=sym,
                        side=side.value,
                        data={
                            "entry_order_id": entry_order_id,
                            "sl_order_id": sl_order_id,
                            "quantity": actual_qty,
                            "entry_price": actual_entry,
                            "initial_stop": initial_stop,
                            "target_price": managed.target_price,
                        },
                        explanation=f"Placed entry, target ({managed.target_price:.2f}), and protective stop for {sym} ({actual_qty} shares)",
                    )
                    broker_action = f"BUY_ENTRY_AND_SL_{initial_stop}" if side == Side.BUY else f"SELL_ENTRY_AND_SL_{initial_stop}"
                else:
                    # Accepted on orderbook but unfilled yet — do NOT place naked SL
                    managed.quantity = 0
                    managed.average_entry = marketable_entry_price
                    managed.best_favorable_price = marketable_entry_price
                    managed.r_value = abs(marketable_entry_price - initial_stop)
                    managed.phase = PositionPhase.ENTERING
                    actual_qty = sizing.quantity
                    actual_entry = marketable_entry_price

                    risk_positions.append(
                        PositionState(
                            symbol=sym,
                            side=side,
                            quantity=sizing.quantity,
                            average_entry=marketable_entry_price,
                            current_price=marketable_entry_price,
                            protective_stop_price=initial_stop,
                            initial_stop_price=initial_stop,
                            is_protected=False,
                            strategy_tag=tag,
                        )
                    )

                    self.journal.log_event(
                        event_type="ENTRY_ORDER_PENDING",
                        symbol=sym,
                        side=side.value,
                        data={
                            "entry_order_id": entry_order_id,
                            "quantity": sizing.quantity,
                            "order_price": marketable_entry_price,
                            "initial_stop": initial_stop,
                            "target_price": managed.target_price,
                        },
                        explanation=f"Submitted {side.value} entry {sizing.quantity} {sym} @ {marketable_entry_price:.2f}; awaiting fill before placing SL",
                    )
                    broker_action = f"SUBMITTED_ENTRY_{marketable_entry_price}"

                decisions.append(
                    StrategyDecision(
                        decision=sig.decision,
                        symbol=sym,
                        side=side,
                        timestamp_ist=now,
                        reason_codes=["ENTRY_SUBMITTED"],
                        explanation=f"Submitted {sig.decision.value} for {actual_qty} shares of {sym}",
                        gates=sig.gates + [sizing.gate, risk_status.gate],
                        quantity=actual_qty,
                        entry_limit=actual_entry,
                        initial_stop=initial_stop,
                        risk_rupees=sizing.trade_risk_rupees,
                        estimated_margin=sizing.notional_value / sizing.effective_leverage,
                        max_notional=sizing.per_symbol_budget,
                        broker_action=broker_action,
                    )
                )
                entries_submitted += 1
                if entries_submitted >= max_new:
                    break
            except Exception as e:
                logger.error("Failed to place order for %s: %s", sym, e)
                decisions.append(
                    StrategyDecision(
                        decision=Decision.HALT,
                        symbol=sym,
                        side=side,
                        timestamp_ist=now,
                        reason_codes=["ORDER_PLACEMENT_EXCEPTION"],
                        explanation=f"Order placement failed: {e}",
                    )
                )

        return decisions


# ---------------------------------------------------------------------------
# Cross-Sectional Radar Merger & Conviction Ranker Loop
# ---------------------------------------------------------------------------




def select_best_entries_for_bar(
    benchmark_bar: BenchmarkSnapshot,
    candidate_bars: dict[str, StockCandidateBar],
    open_positions: dict[str, dict],
    realized_daily_pnl_net: float,
    cfg: dict,
    kite_client=None,
) -> list[tuple[TradeSignal, PositionSizeResult]]:
    """
    Evaluates all stocks on the active radar at 5-minute bar close, ranks passing
    candidates by Conviction Score, and returns the #1 trade to execute.
    """
    from apex3.strategy.regime import BenchmarkSnapshot, MarketRegime, evaluate_market_regime
    from apex3.strategy.signal import StockCandidateBar, TradeSignal, evaluate_candidate_signal
    from apex3.strategy.sizer import PositionSizeResult, calculate_position_size

    acc_cfg = cfg.get("account", {})
    risk_cfg = cfg.get("risk_management", cfg.get("risk", {}))

    # Check Daily Loss Limit (-₹240 on ₹15,000 capital)
    starting_cap = float(acc_cfg.get("starting_capital", 15000.0))
    daily_loss_pct = float(risk_cfg.get("daily_loss_limit_pct", 0.0160))
    if daily_loss_pct > 0.1:
        daily_loss_pct /= 100.0
    max_daily_loss = -1.0 * starting_cap * daily_loss_pct
    if realized_daily_pnl_net <= max_daily_loss:
        return []

    max_slots = int(risk_cfg.get("max_concurrent_positions", 2))
    if len(open_positions) >= max_slots:
        return []

    # Slot 2 Gate: If req_r > 0, only allow 2nd position when Slot 1 is >= req_r in profit
    if len(open_positions) == 1:
        req_r = float(risk_cfg.get("second_slot_requires_slot1_profit_r", 0.0))
        if req_r > 0.0:
            first_pos = next(iter(open_positions.values()))
            if first_pos.get("unrealized_r", 0.0) < req_r:
                return []

    # Step 1: Evaluate NIFTY 50 Regime
    regime = evaluate_market_regime(benchmark_bar, cfg)
    regime_val = regime.value if hasattr(regime, "value") else str(regime)
    if regime_val == "NEUTRAL":
        return []

    # Step 2: Scan all symbols in merged radar
    active_radar = build_active_radar(cfg)
    passing_signals: list[TradeSignal] = []

    for symbol in active_radar:
        if symbol in open_positions or symbol not in candidate_bars:
            continue
        sig = evaluate_candidate_signal(
            bar=candidate_bars[symbol],
            regime=regime,
            active_positions_count=len(open_positions),
            cfg=cfg,
        )
        if sig is not None:
            passing_signals.append(sig)

    if not passing_signals:
        return []

    # Step 3: Sort by highest Conviction Score and take at most max_new_entries_per_bar (1)
    passing_signals.sort(key=lambda s: s.conviction_score, reverse=True)
    max_new = int(risk_cfg.get("max_new_entries_per_bar", 1))

    selected_orders = []
    for sig in passing_signals[:max_new]:
        size_res = calculate_position_size(
            entry_price=sig.entry_price,
            risk_per_share=sig.levels.risk_per_share,
            target_price=sig.levels.target_price,
            cfg=cfg,
            kite_client=kite_client,
        )
        if size_res is not None:
            selected_orders.append((sig, size_res))

    return selected_orders
