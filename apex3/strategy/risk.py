"""APEX-3 Risk Manager.

Enforces portfolio-level and trade-level risk limits:
1. MAX_SYMBOLS = 3: Never exceed 3 simultaneous strategy positions.
2. RISK_PER_TRADE = 0.25%: Rupee risk of proposed trade <= 0.25% of equity.
3. MAX_COMBINED_OPEN_RISK = 0.75%: Combined stop-distance risk across all open
   positions + proposed trade <= 0.75% of equity.
4. DAILY_LOSS_LIMIT = 1.0%: If realized + unrealized PnL (net of estimated charges)
   is <= -1.0% of equity, block all new entries and initiate risk halt.

WARNING: A risk percentage is not a loss guarantee. Gaps, circuits,
liquidity, API outages, and execution slippage can exceed planned risk.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

from apex3.config import CostsConfig, LimitsConfig, OptionsConfig, RiskConfig
from apex3.models import GateResult, GateStatus, MarginInfo, OrderState, OrderStatus, OrderType, PositionState


@dataclass(frozen=True)
class PortfolioRiskStatus:
    """Current snapshot of portfolio risk exposure."""
    equity_base: float
    open_positions_count: int
    open_risk_rupees: float
    open_risk_pct: float
    realized_pnl: float
    unrealized_pnl: float
    net_day_pnl: float
    net_day_pnl_pct: float
    is_daily_loss_breached: bool
    is_max_positions_reached: bool
    can_open_new_trade: bool
    gate: GateResult
    reasons: list[str] = field(default_factory=list)
    is_capital_below_floor: bool = False
    effective_max_slots: int = 2


def _strict_num(val: object, default: float = 0.0) -> float:
    """Require a real int/float (never silently coerce MagicMock.__float__() == 1.0)."""
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise TypeError(f"Expected numeric margin value, got {type(val).__name__}")
    return float(val)


def cash_equity_base(margin_info: MarginInfo) -> float:
    """Reconstruct cash equity base strictly without over-counting non-cash collateral."""
    net_val = _strict_num(getattr(margin_info, "net_value", 0.0))
    avail = _strict_num(getattr(margin_info, "equity_available", 0.0))
    used = _strict_num(getattr(margin_info, "equity_used", 0.0))
    collateral = max(0.0, _strict_num(getattr(margin_info, "collateral", 0.0)))
    if net_val > 0.0:
        if collateral > 0.0 and net_val > (avail + used + 1e-6):
            return max(0.0, net_val - collateral)
        return net_val
    return max(0.0, avail)


def compute_dynamic_max_slots(
    equity_base: float,
    limits_config: LimitsConfig,
    is_options_mode: bool = False,
    options_config: Optional[OptionsConfig] = None,
) -> int:
    """Dynamically scale maximum concurrent position slots based on live cash equity."""
    floor = (
        float(getattr(options_config, "min_capital_floor_inr", getattr(limits_config, "min_capital_floor", 0.0)))
        if (is_options_mode and options_config is not None)
        else float(getattr(limits_config, "min_capital_floor", 0.0))
    )
    if equity_base <= 0.0 or (floor > 0.0 and equity_base < floor):
        return 0
    ceiling = int(getattr(limits_config, "max_slots_ceiling", None) or limits_config.max_symbols or 1)
    ceiling = max(1, ceiling)
    if not getattr(limits_config, "dynamic_slot_scaling", True):
        return max(1, min(ceiling, int(limits_config.max_symbols)))
    if is_options_mode and options_config is not None:
        per_slot = max(1.0, float(getattr(options_config, "capital_per_slot_inr", 35_000.0)))
    else:
        per_slot = max(1.0, float(getattr(limits_config, "equity_per_slot_inr", 7500.0)))
    scaled = max(1, int(equity_base // per_slot))
    return min(ceiling, scaled)


def verified_option_stop_price(order: Optional[OrderState], expected_quantity: int) -> float:
    """Return an option SL limit only when the broker confirms full-quantity protection is active."""
    if order is None or expected_quantity <= 0:
        return 0.0
    if order.status != OrderStatus.TRIGGER_PENDING:
        return 0.0

    request = getattr(order, "request", None)
    if request is None or getattr(request, "order_type", None) != OrderType.SL:
        return 0.0
    requested_quantity = int(getattr(request, "quantity", 0) or getattr(order, "quantity", 0) or 0)
    filled_quantity = max(0, int(getattr(order, "filled_quantity", 0) or 0))
    pending_quantity = max(0, int(getattr(order, "pending_quantity", 0) or 0))
    if pending_quantity <= 0:
        pending_quantity = max(0, requested_quantity - filled_quantity)
    price = float(getattr(request, "price", 0.0) or 0.0)
    if (pending_quantity != expected_quantity or not math.isfinite(price) or price <= 0.0
            or request.exchange != "NFO" or request.side.value != "SELL"
            or not price < request.trigger_price):
        return 0.0
    return price


def calculate_position_risk(position: PositionState, costs: Optional[CostsConfig] = None) -> float:
    """Calculate open stop-distance rupee risk for an existing position.

    Risk = Quantity * abs(Current_Stop - Average_Entry)
    If stop has trailed past entry into profit, risk is 0.0.
    """
    if position.quantity <= 0:
        return 0.0

    mult = max(1, int(getattr(position, "lot_multiplier", 1) or 1))
    is_nfo = str(getattr(position, "exchange", "NSE") or "NSE").upper() == "NFO"
    if position.protective_stop_price <= 0:
        if not is_nfo:
            return 0.0
        if position.side.value != "BUY" or position.average_entry <= 0:
            return math.inf
        premium_risk = position.quantity * mult * position.average_entry
        if costs is None:
            return premium_risk
        # If the option becomes worthless, include the full premium and the
        # fixed brokerage/GST that would be charged if a closing order executes.
        closing_brokerage = max(0.0, costs.option_brokerage_per_order)
        closing_gst = closing_brokerage * max(0.0, costs.gst_pct) / 100.0
        return premium_risk + closing_brokerage + closing_gst

    if position.side.value == "BUY":
        if position.protective_stop_price >= position.average_entry:
            return 0.0  # Stop has locked profit / break-even
        gross_risk = position.quantity * mult * (position.average_entry - position.protective_stop_price)
    else:  # SELL
        if position.protective_stop_price <= position.average_entry:
            return 0.0  # Short stop locked profit / break-even
        gross_risk = position.quantity * mult * (position.protective_stop_price - position.average_entry)

    if costs is None or not is_nfo:
        return gross_risk

    closing_side = "SELL" if position.side.value == "BUY" else "BUY"
    exit_turnover = position.protective_stop_price * position.quantity * mult
    brokerage = max(0.0, costs.option_brokerage_per_order)
    stt = exit_turnover * max(0.0, costs.option_stt_sell_pct) / 100.0 if closing_side == "SELL" else 0.0
    exchange_txn = exit_turnover * max(0.0, costs.option_exchange_txn_pct) / 100.0
    sebi = exit_turnover * max(0.0, costs.sebi_turnover_pct) / 100.0
    gst = (brokerage + exchange_txn + sebi) * max(0.0, costs.gst_pct) / 100.0
    stamp = exit_turnover * max(0.0, costs.option_stamp_duty_buy_pct) / 100.0 if closing_side == "BUY" else 0.0
    return gross_risk + brokerage + stt + exchange_txn + sebi + gst + stamp


def evaluate_portfolio_risk(
    open_positions: list[PositionState],
    margin_info: MarginInfo,
    proposed_trade_risk_rupees: float,
    limits_config: LimitsConfig,
    risk_config: RiskConfig,
    additional_realized_pnl: float = 0.0,
    estimated_charges: float = 0.0,
    effective_max_slots: Optional[int] = None,
    min_capital_floor_override: Optional[float] = None,
    is_options_mode: bool = False,
    options_config: Optional[OptionsConfig] = None,
    costs: Optional[CostsConfig] = None,
) -> PortfolioRiskStatus:
    """Evaluate whether a proposed trade can be taken without breaching any risk limits.

    Args:
        open_positions: List of current strategy-owned positions
        margin_info: Broker margin snapshot
        proposed_trade_risk_rupees: Rupee risk of the candidate trade (0 if only checking status)
        limits_config: LimitsConfig (max_symbols, etc.)
        risk_config: RiskConfig (per-trade, combined, daily loss)
        additional_realized_pnl: Realized P&L from closed trades today
        estimated_charges: Estimated brokerage + taxes incurred today
        effective_max_slots: Optional dynamic concurrent slot cap computed from live equity
        min_capital_floor_override: Optional minimum capital floor override

    Returns:
        PortfolioRiskStatus containing pass/fail gate and current risk metrics.
    """
    equity_base = cash_equity_base(margin_info)
    if equity_base <= 0:
        return PortfolioRiskStatus(
            equity_base=equity_base,
            open_positions_count=len(open_positions),
            open_risk_rupees=0.0,
            open_risk_pct=0.0,
            realized_pnl=additional_realized_pnl,
            unrealized_pnl=0.0,
            net_day_pnl=additional_realized_pnl - estimated_charges,
            net_day_pnl_pct=0.0,
            is_daily_loss_breached=True,
            is_max_positions_reached=True,
            can_open_new_trade=False,
            gate=GateResult(
                name="PORTFOLIO_RISK",
                status=GateStatus.FAIL,
                reason="Equity base is zero or negative; trading blocked",
                data={"equity_base": equity_base},
            ),
            reasons=["ZERO_OR_NEGATIVE_EQUITY"],
            is_capital_below_floor=True,
            effective_max_slots=0,
        )

    floor = float(
        min_capital_floor_override
        if min_capital_floor_override is not None
        else (
            getattr(options_config, "min_capital_floor_inr", getattr(limits_config, "min_capital_floor", 0.0))
            if (is_options_mode and options_config is not None)
            else getattr(limits_config, "min_capital_floor", 0.0)
        )
    )
    is_capital_below_floor = floor > 0.0 and equity_base < floor
    active_max_slots = (
        int(effective_max_slots)
        if effective_max_slots is not None
        else compute_dynamic_max_slots(
            equity_base,
            limits_config,
            is_options_mode=is_options_mode,
            options_config=options_config,
        )
    )
    if is_capital_below_floor:
        active_max_slots = 0

    # 1. Open Positions Count
    open_count = len([p for p in open_positions if p.quantity > 0])
    is_max_positions = open_count >= max(1, active_max_slots) if not is_capital_below_floor else True

    # 2. Open Risk across all active positions
    current_open_risk = sum(calculate_position_risk(p, costs) for p in open_positions if p.quantity > 0)
    total_potential_open_risk = current_open_risk + proposed_trade_risk_rupees
    total_open_risk_pct = (total_potential_open_risk / equity_base) * 100.0

    # 3. Daily PnL (Realized + Unrealized - Estimated Charges)
    total_realized = sum(p.realized_pnl for p in open_positions) + additional_realized_pnl
    total_unrealized = sum(p.unrealized_pnl for p in open_positions if p.quantity > 0)
    net_day_pnl = total_realized + total_unrealized - estimated_charges
    net_day_pnl_pct = (net_day_pnl / equity_base) * 100.0

    # Daily loss limit check (negative value)
    daily_loss_limit_rupees = -(equity_base * (risk_config.daily_loss_limit_pct / 100.0))
    is_daily_loss_breached = net_day_pnl <= daily_loss_limit_rupees

    # 4. Evaluate Gate
    reasons: list[str] = []
    can_open = True

    if is_capital_below_floor:
        can_open = False
        reasons.append(
            f"Minimum capital floor breached: Live cash equity ₹{equity_base:,.2f} < floor ₹{floor:,.2f}"
        )

    if is_daily_loss_breached:
        can_open = False
        reasons.append(
            f"Daily loss limit breached: Net P&L ₹{net_day_pnl:,.2f} ({net_day_pnl_pct:.2f}%) <= limit ₹{daily_loss_limit_rupees:,.2f} (-{risk_config.daily_loss_limit_pct}%)"
        )

    if proposed_trade_risk_rupees > 0:
        if is_max_positions:
            can_open = False
            reasons.append(
                f"Max simultaneous positions reached ({open_count}/{active_max_slots})"
            )

        if total_open_risk_pct > risk_config.max_combined_open_risk_pct:
            can_open = False
            reasons.append(
                f"Combined open risk ({total_open_risk_pct:.2f}%) exceeds max ({risk_config.max_combined_open_risk_pct}%)"
            )

        per_trade_risk_pct = (proposed_trade_risk_rupees / equity_base) * 100.0
        # Allow tiny float leeway (0.01%) for rounding
        if per_trade_risk_pct > (risk_config.risk_per_trade_pct + 0.01):
            can_open = False
            reasons.append(
                f"Per-trade risk ({per_trade_risk_pct:.2f}%) exceeds max ({risk_config.risk_per_trade_pct}%)"
            )

    gate_status = GateStatus.PASS if can_open else GateStatus.FAIL
    gate_reason = "Risk checks passed" if can_open else "; ".join(reasons)

    return PortfolioRiskStatus(
        equity_base=equity_base,
        open_positions_count=open_count,
        open_risk_rupees=current_open_risk,
        open_risk_pct=(current_open_risk / equity_base) * 100.0,
        realized_pnl=total_realized,
        unrealized_pnl=total_unrealized,
        net_day_pnl=net_day_pnl,
        net_day_pnl_pct=net_day_pnl_pct,
        is_daily_loss_breached=is_daily_loss_breached,
        is_max_positions_reached=is_max_positions,
        can_open_new_trade=can_open,
        gate=GateResult(
            name="PORTFOLIO_RISK",
            status=gate_status,
            reason=gate_reason,
            data={
                "equity_base": equity_base,
                "net_pnl": net_day_pnl,
                "open_risk_pct": total_open_risk_pct,
                "positions_count": open_count,
                "effective_max_slots": active_max_slots,
                "min_capital_floor": floor,
            },
        ),
        reasons=reasons,
        is_capital_below_floor=is_capital_below_floor,
        effective_max_slots=active_max_slots,
    )
