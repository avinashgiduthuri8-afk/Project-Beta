"""Deterministic 5-Factor Strategy Health Scoring Rubric for Module 14 (AI Learner).

Adapts the quantitative 5-factor evaluation rubric to Indian cash-equity trade journals,
scoring strategies across:
  1. Profit Factor (25%)
  2. Win Rate (20%)
  3. Max Drawdown Resilience (25%)
  4. Sample Significance (15%)
  5. Win/Loss Payoff Ratio (15%)

Produces explainable factor scores, health grades, and sample-dampened calibration
proposals strictly bounded within CalibrationSafety invariants ([0.80x-1.20x], [85-95]).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Sequence

CENT = Decimal("0.01")
ZERO = Decimal("0")
HUNDRED = Decimal("100")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _clamp(value: Decimal, low: Decimal, high: Decimal) -> Decimal:
    return max(low, min(high, value))


def _lerp(value: Decimal, x0: Decimal, x1: Decimal, y0: Decimal, y1: Decimal) -> Decimal:
    if value <= x0:
        return y0
    if value >= x1:
        return y1
    ratio = (value - x0) / (x1 - x0)
    return y0 + ratio * (y1 - y0)


@dataclass(frozen=True, slots=True)
class StrategyHealthReport:
    strategy: str
    trade_count: int
    win_rate: Decimal
    profit_factor: Decimal
    max_drawdown_pct: Decimal
    payoff_ratio: Decimal
    profit_factor_score: Decimal
    win_rate_score: Decimal
    drawdown_score: Decimal
    sample_size_score: Decimal
    payoff_score: Decimal
    composite_score: Decimal
    grade: str
    weight_multiplier: Decimal
    confluence_threshold: Decimal

    def calibration_dict(self) -> dict[str, str]:
        return {
            "strategy": self.strategy,
            "weight_multiplier": str(self.weight_multiplier),
            "confluence_threshold": str(self.confluence_threshold),
        }

    def evidence_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "trade_count": self.trade_count,
            "win_rate": str(self.win_rate),
            "profit_factor": str(self.profit_factor),
            "max_drawdown_pct": str(self.max_drawdown_pct),
            "payoff_ratio": str(self.payoff_ratio),
            "factors": {
                "profit_factor_score": str(self.profit_factor_score),
                "win_rate_score": str(self.win_rate_score),
                "drawdown_score": str(self.drawdown_score),
                "sample_size_score": str(self.sample_size_score),
                "payoff_score": str(self.payoff_score),
            },
            "composite_score": str(self.composite_score),
            "grade": self.grade,
        }


class StrategyHealthScorer:
    """Computes 5-factor strategy health scores and bounded parameter calibrations."""

    def __init__(
        self,
        initial_capital: Decimal = Decimal("15000"),
        target_sample_size: int = 30,
    ) -> None:
        self.initial_capital = Decimal(str(initial_capital))
        self.target_sample_size = max(1, int(target_sample_size))

    def evaluate(self, strategy: str, pnls: Sequence[Decimal]) -> StrategyHealthReport:
        n = len(pnls)
        if n == 0:
            return StrategyHealthReport(
                strategy=strategy,
                trade_count=0,
                win_rate=Decimal("0.00"),
                profit_factor=Decimal("0.00"),
                max_drawdown_pct=Decimal("0.00"),
                payoff_ratio=Decimal("0.00"),
                profit_factor_score=Decimal("0.00"),
                win_rate_score=Decimal("0.00"),
                drawdown_score=Decimal("100.00"),
                sample_size_score=Decimal("0.00"),
                payoff_score=Decimal("0.00"),
                composite_score=Decimal("25.00"),
                grade="NEUTRAL",
                weight_multiplier=Decimal("1.00"),
                confluence_threshold=Decimal("90.00"),
            )

        wins = [p for p in pnls if p > 0]
        losses = [abs(p) for p in pnls if p < 0]
        gross_profit = sum(wins, ZERO)
        gross_loss = sum(losses, ZERO)

        win_rate = Decimal(len(wins)) / Decimal(n)
        if gross_loss > 0:
            raw_pf = gross_profit / gross_loss
        elif gross_profit > 0:
            raw_pf = Decimal("3.00")
        else:
            raw_pf = ZERO

        avg_win = (gross_profit / Decimal(len(wins))) if wins else ZERO
        avg_loss = (gross_loss / Decimal(len(losses))) if losses else ZERO
        if avg_loss > 0:
            raw_payoff = avg_win / avg_loss
        elif avg_win > 0:
            raw_payoff = Decimal("2.50")
        else:
            raw_payoff = ZERO

        # Peak-to-trough drawdown across sequential trade P&Ls
        equity = self.initial_capital
        peak = self.initial_capital
        max_dd_pct = ZERO
        for p in pnls:
            equity += p
            if equity > peak:
                peak = equity
            if peak > 0:
                dd = ((peak - equity) / peak) * HUNDRED
                if dd > max_dd_pct:
                    max_dd_pct = dd

        # 1. Profit Factor Score (25%)
        if raw_pf < Decimal("1.00"):
            pf_score = _lerp(raw_pf, Decimal("0.80"), Decimal("1.00"), ZERO, Decimal("35"))
        elif raw_pf < Decimal("1.50"):
            pf_score = _lerp(raw_pf, Decimal("1.00"), Decimal("1.50"), Decimal("35"), Decimal("80"))
        else:
            pf_score = _lerp(raw_pf, Decimal("1.50"), Decimal("2.20"), Decimal("80"), HUNDRED)

        # 2. Win Rate Score (20%)
        wr_score = _lerp(win_rate, Decimal("0.30"), Decimal("0.65"), ZERO, HUNDRED)

        # 3. Drawdown Resilience Score (25%)
        if max_dd_pct <= Decimal("5.0"):
            dd_score = _lerp(max_dd_pct, ZERO, Decimal("5.0"), HUNDRED, Decimal("85"))
        elif max_dd_pct <= Decimal("15.0"):
            dd_score = _lerp(max_dd_pct, Decimal("5.0"), Decimal("15.0"), Decimal("85"), Decimal("25"))
        else:
            dd_score = _lerp(max_dd_pct, Decimal("15.0"), Decimal("20.0"), Decimal("25"), ZERO)

        # 4. Sample Significance Score (15%)
        sample_ratio = _clamp(Decimal(n) / Decimal(self.target_sample_size), ZERO, Decimal("1"))
        sample_score = sample_ratio * HUNDRED

        # 5. Payoff Ratio Score (15%)
        payoff_score = _lerp(raw_payoff, Decimal("0.50"), Decimal("2.20"), ZERO, HUNDRED)

        composite = _clamp(
            pf_score * Decimal("0.25")
            + wr_score * Decimal("0.20")
            + dd_score * Decimal("0.25")
            + sample_score * Decimal("0.15")
            + payoff_score * Decimal("0.15"),
            ZERO,
            HUNDRED,
        )

        # Negative-expectancy cap: a money-losing strategy (PF < 1.0) can never score >= 50
        if raw_pf < Decimal("1.00"):
            composite = min(composite, _clamp(Decimal("42.00") * raw_pf, ZERO, Decimal("44.00")))

        if composite >= Decimal("80"):
            grade = "EXCELLENT"
        elif composite >= Decimal("65"):
            grade = "HEALTHY"
        elif composite >= Decimal("45"):
            grade = "NEUTRAL"
        elif composite >= Decimal("30"):
            grade = "WEAK"
        else:
            grade = "QUARANTINE_WATCH"

        # Sample-confidence dampening prevents noisy 2-3 trade runs from hitting hard bounds
        confidence = Decimal("0.35") + Decimal("0.65") * sample_ratio
        edge = (composite - Decimal("50")) / Decimal("50")  # [-1.0, +1.0]

        multiplier = _q2(
            _clamp(
                Decimal("1.00") + edge * confidence * Decimal("0.20"),
                Decimal("0.80"),
                Decimal("1.20"),
            )
        )
        threshold = _q2(
            _clamp(
                Decimal("90.00") - edge * confidence * Decimal("5.00"),
                Decimal("85.00"),
                Decimal("95.00"),
            )
        )

        return StrategyHealthReport(
            strategy=strategy,
            trade_count=n,
            win_rate=_q2(win_rate),
            profit_factor=_q2(raw_pf),
            max_drawdown_pct=_q2(max_dd_pct),
            payoff_ratio=_q2(raw_payoff),
            profit_factor_score=_q2(pf_score),
            win_rate_score=_q2(wr_score),
            drawdown_score=_q2(dd_score),
            sample_size_score=_q2(sample_score),
            payoff_score=_q2(payoff_score),
            composite_score=_q2(composite),
            grade=grade,
            weight_multiplier=multiplier,
            confluence_threshold=threshold,
        )
