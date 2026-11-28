"""Priority 7C Forward Paper Qualification Gate evaluator for Project Beta.

Enforces deterministic mathematical criteria before any live broker adapter
(Priority 7D) may ever be considered:
  1. Minimum 200 closed forward paper trades.
  2. Post-charge Net Profit Factor >= 1.30.
  3. Peak-to-trough Net Equity Drawdown <= 10.0%.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Sequence

CENT = Decimal("0.01")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class QualificationReport:
    closed_trades: int
    required_trades: int
    wins: int
    losses: int
    win_rate_pct: Decimal
    gross_profit: Decimal
    gross_loss: Decimal
    profit_factor: Decimal
    required_profit_factor: Decimal
    net_pnl: Decimal
    total_charges: Decimal
    max_drawdown_pct: Decimal
    max_allowed_drawdown_pct: Decimal
    qualified: bool
    blockers: tuple[str, ...]

    @property
    def progress_pct(self) -> Decimal:
        if self.required_trades <= 0:
            return Decimal("100.00")
        raw = (Decimal(self.closed_trades) / Decimal(self.required_trades)) * Decimal("100")
        return _q2(min(Decimal("100"), raw))


class PaperQualificationGate:
    """Evaluates beta_journal trade history against Priority 7C readiness thresholds."""

    def __init__(
        self,
        min_closed_trades: int = 200,
        min_profit_factor: Decimal = Decimal("1.30"),
        max_drawdown_pct: Decimal = Decimal("10.00"),
    ) -> None:
        self.min_closed_trades = int(min_closed_trades)
        self.min_profit_factor = Decimal(str(min_profit_factor))
        self.max_drawdown_pct = Decimal(str(max_drawdown_pct))

    def evaluate(
        self,
        journal_rows: Sequence[dict[str, Any]],
        initial_capital: Decimal = Decimal("15000"),
    ) -> QualificationReport:
        capital = Decimal(str(initial_capital))
        closed_trades = len(journal_rows)
        wins = 0
        losses = 0
        gross_profit = Decimal("0")
        gross_loss = Decimal("0")
        net_pnl = Decimal("0")
        total_charges = Decimal("0")

        equity = capital
        peak_equity = capital
        max_dd_pct = Decimal("0")

        for row in journal_rows:
            pnl = Decimal(str(row.get("net_pnl", "0")))
            entry_fee = Decimal(str(row.get("entry_charges", "0")))
            exit_fee = Decimal(str(row.get("exit_charges", "0")))

            net_pnl += pnl
            total_charges += entry_fee + exit_fee

            if pnl > 0:
                wins += 1
                gross_profit += pnl
            elif pnl < 0:
                losses += 1
                gross_loss += abs(pnl)

            equity += pnl
            if equity > peak_equity:
                peak_equity = equity
            if peak_equity > 0:
                dd_pct = ((peak_equity - equity) / peak_equity) * Decimal("100")
                if dd_pct > max_dd_pct:
                    max_dd_pct = dd_pct

        win_rate_pct = (
            _q2((Decimal(wins) / Decimal(closed_trades)) * Decimal("100"))
            if closed_trades > 0
            else Decimal("0.00")
        )
        if gross_loss > 0:
            profit_factor = _q2(gross_profit / gross_loss)
        elif gross_profit > 0:
            profit_factor = Decimal("999.99")
        else:
            profit_factor = Decimal("0.00")

        max_dd_pct = _q2(max_dd_pct)

        blockers: list[str] = []
        if closed_trades < self.min_closed_trades:
            blockers.append(f"INSUFFICIENT_TRADES ({closed_trades}/{self.min_closed_trades})")
        if profit_factor < self.min_profit_factor:
            blockers.append(
                f"PROFIT_FACTOR_BELOW_MIN ({profit_factor} < {self.min_profit_factor})"
            )
        if max_dd_pct > self.max_drawdown_pct:
            blockers.append(
                f"MAX_DRAWDOWN_EXCEEDED ({max_dd_pct}% > {self.max_drawdown_pct}%)"
            )

        return QualificationReport(
            closed_trades=closed_trades,
            required_trades=self.min_closed_trades,
            wins=wins,
            losses=losses,
            win_rate_pct=win_rate_pct,
            gross_profit=_q2(gross_profit),
            gross_loss=_q2(gross_loss),
            profit_factor=profit_factor,
            required_profit_factor=self.min_profit_factor,
            net_pnl=_q2(net_pnl),
            total_charges=_q2(total_charges),
            max_drawdown_pct=max_dd_pct,
            max_allowed_drawdown_pct=self.max_drawdown_pct,
            qualified=len(blockers) == 0,
            blockers=tuple(blockers),
        )
