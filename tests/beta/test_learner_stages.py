from datetime import datetime, timezone
from decimal import Decimal

import aiosqlite
import pytest

from core.repository.beta_store import BetaStore
from learner.indian_service import IndianLearnerService


async def add_journal(conn, journal_id, pnl="100", exchange="NSE", timestamp=None, strategy="STE"):
    await conn.execute(
        """INSERT INTO beta_journal
        (id,position_id,symbol,exchange,strategy,quantity,entry_price,exit_price,net_pnl,exit_timestamp)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (journal_id, f"pos-{journal_id}", "RELIANCE", exchange, strategy, 2, "100", "110", pnl,
         timestamp or datetime.now(timezone.utc).isoformat()),
    )
    await conn.commit()


@pytest.mark.asyncio
async def test_learner_runs_stages_eight_to_ten_and_is_idempotent():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    store = BetaStore(conn)
    await store.initialize()
    await add_journal(conn, "j1", "100")
    await add_journal(conn, "j2", "-20")
    learner = IndianLearnerService(conn, min_trades=2)
    first = await learner.run_cycle()
    second = await learner.run_cycle()
    assert first["status"] == "COMPLETED"
    assert first["stages"] == [8, 9, 10]
    assert Decimal(first["calibration"]["weight_multiplier"]) <= Decimal("1.20")
    assert second["new_audits"] == 0
    await conn.close()


@pytest.mark.asyncio
async def test_learner_fails_closed_on_malformed_journal():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    store = BetaStore(conn)
    await store.initialize()
    await add_journal(conn, "bad", "NaN", exchange="NASDAQ", timestamp="missing")
    report = await IndianLearnerService(conn, min_trades=1).run_cycle()
    assert report["status"] == "FAILED"
    assert report["invalid_rows"] == 1
    async with conn.execute("SELECT COUNT(*) FROM beta_learning_audit") as cursor:
        assert (await cursor.fetchone())[0] == 0
    await conn.close()


def test_five_factor_strategy_health_scorer_penalizes_negative_expectancy_high_winrate_trap():
    """Verify 5-factor scorer catches high win-rate strategies with catastrophic losses (negative expectancy)."""
    from services.learner.scoring import StrategyHealthScorer

    scorer = StrategyHealthScorer(initial_capital=Decimal("15000"), target_sample_size=30)

    # Trap: 70% win rate (21 tiny +5 INR wins), 30% huge losses (9 x -60 INR losses -> net -435, PF = 0.19)
    trap_pnls = [Decimal("5")] * 21 + [Decimal("-60")] * 9
    trap_report = scorer.evaluate("BBS", trap_pnls)
    assert trap_report.win_rate == Decimal("0.70")
    assert trap_report.profit_factor < Decimal("0.50")
    assert trap_report.composite_score < Decimal("50.00")
    assert trap_report.weight_multiplier < Decimal("1.00")
    assert trap_report.confluence_threshold > Decimal("90.00")

    # Strong edge: 60% win rate (18 x +45 INR wins, 12 x -20 INR losses -> PF = 3.38, Payoff = 2.25)
    strong_pnls = [Decimal("45") if i % 5 in (0, 1, 2) else Decimal("-20") for i in range(30)]
    strong_report = scorer.evaluate("VCP", strong_pnls)
    assert strong_report.grade in {"EXCELLENT", "HEALTHY"}
    assert strong_report.composite_score >= Decimal("80.00")
    assert Decimal("1.05") <= strong_report.weight_multiplier <= Decimal("1.20")
    assert Decimal("85.00") <= strong_report.confluence_threshold <= Decimal("89.00")


@pytest.mark.asyncio
async def test_learner_evaluates_multiple_strategies_independently_with_five_factor_evidence():
    """Verify IndianLearnerService produces distinct 5-factor calibrations per strategy instead of hardcoding STE."""
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    store = BetaStore(conn)
    await store.initialize()

    # VCP outperforms strongly; NR7 loses repeatedly
    for idx, pnl in enumerate(["50", "45", "-15", "60"]):
        await add_journal(conn, f"vcp-{idx}", pnl=pnl, strategy="VCP")
    for idx, pnl in enumerate(["-40", "-35", "-30"]):
        await add_journal(conn, f"nr7-{idx}", pnl=pnl, strategy="NR7")

    report = await IndianLearnerService(conn, min_trades=3).run_cycle()
    assert report["status"] == "COMPLETED"
    assert set(report["calibrations"].keys()) == {"VCP", "NR7"}
    assert Decimal(report["calibrations"]["VCP"]["weight_multiplier"]) > Decimal(
        report["calibrations"]["NR7"]["weight_multiplier"]
    )
    assert Decimal(report["calibrations"]["VCP"]["confluence_threshold"]) < Decimal(
        report["calibrations"]["NR7"]["confluence_threshold"]
    )
    assert "factors" in report["health_reports"]["VCP"]
    assert report["health_reports"]["NR7"]["grade"] in {"WEAK", "QUARANTINE_WATCH"}
    await conn.close()
