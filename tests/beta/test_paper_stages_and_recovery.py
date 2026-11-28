from datetime import datetime, timedelta, timezone
from decimal import Decimal

import aiosqlite
import pytest

from core.repository.beta_store import BetaStore
from core.repository.paper_execution_repo import PaperExecutionRepository
from execution.indian_charges import IndianEquityChargeModel
from market.models import MarketQuote
from market.symbols import StockSymbol
from paper.execution.fill_simulator import PaperOrder, PaperFillSimulator
from paper.indian_service import IndianPaperService


def test_indian_charge_model_names_every_component():
    charge = IndianEquityChargeModel().estimate("BUY", Decimal("100"), 10, "NSE")
    assert charge.total > 0
    assert set(charge.as_dict()) == {"brokerage", "stt", "exchange_charge", "sebi_charge", "gst", "stamp_duty", "slippage", "total"}


def test_fill_simulator_market_limit_and_stop_rules():
    now = datetime.now(timezone.utc)
    quote = MarketQuote(StockSymbol.parse("NSE:RELIANCE"), Decimal("100"), now, "YAHOO", 0)
    simulator = PaperFillSimulator(max_quote_age=timedelta(seconds=30))
    assert simulator.fill(PaperOrder("o1", "BUY", "MARKET", 2), quote, now)
    assert simulator.fill(PaperOrder("o2", "BUY", "LIMIT", 2, limit_price=Decimal("101")), quote, now)
    assert simulator.fill(PaperOrder("o3", "BUY", "LIMIT", 2, limit_price=Decimal("99")), quote, now) is None
    assert simulator.fill(PaperOrder("o4", "BUY", "STOP", 2, stop_price=Decimal("99")), quote, now)


@pytest.mark.asyncio
async def test_paper_stages_are_persistently_idempotent_across_restart():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    store = BetaStore(conn)
    await store.initialize()
    repo = PaperExecutionRepository(conn)
    await repo.initialize_account(Decimal("10000"))
    symbol = StockSymbol.parse("NSE:RELIANCE")
    now = datetime.now(timezone.utc)
    signal = {"id": "sig-1", "symbol": "RELIANCE", "exchange": "NSE", "strategy": "STE", "price": "100", "mode": "PAPER"}
    quote = MarketQuote(symbol, Decimal("100"), now, "YAHOO", 0)

    first_service = IndianPaperService(PaperExecutionRepository(conn), allocation=Decimal("1000"))
    restarted_service = IndianPaperService(PaperExecutionRepository(conn), allocation=Decimal("1000"))
    first = await first_service.handle_signal(signal, quote, now)
    second = await restarted_service.handle_signal(signal, quote, now)

    assert first["stages"] == [6, 7]
    assert first["opened"] is True
    assert first["quantity"] == 9
    assert second["opened"] is False
    assert second["reason"] == "SIGNAL_ALREADY_CONSUMED"
    assert await repo.position_count() == 1
    await conn.close()


@pytest.mark.asyncio
async def test_paper_rejects_one_share_when_all_in_cost_exceeds_allocation():
    """Verify that high-priced stocks (e.g. ₹2,950) buy at least 1 whole share even if allocation is lower."""
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    store = BetaStore(conn)
    await store.initialize()
    repo = PaperExecutionRepository(conn)
    await repo.initialize_account(Decimal("10000"))  # ₹10,000 account cash

    symbol = StockSymbol.parse("NSE:RELIANCE")
    now = datetime.now(timezone.utc)
    # Reliance trading at ₹2,950.00
    quote = MarketQuote(symbol, Decimal("2950.00"), now, "YAHOO", 0)
    signal = {
        "id": "sig-reliance-1",
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "strategy": "VCP",
        "price": "2950.00",
        "mode": "PAPER",
        "stop_loss": "2800.00",
        "take_profit": "3300.00",
        "timeframe": "1d",
    }

    # Allocation budget is only ₹1,000, which is less than 1 share's price (₹2,950)
    service = IndianPaperService(repo, allocation=Decimal("1000"))
    result = await service.handle_signal(signal, quote, now)

    assert result == {"stages": [6], "opened": False, "reason": "NOT_AFFORDABLE"}
    assert await repo.position_count() == 0
    assert await repo.cash() == Decimal("10000")

    await conn.close()


@pytest.mark.asyncio
async def test_paper_evaluates_swing_exits_for_tp_and_sl():
    """Verify that PaperService automatically closes swing positions when TP or SL is triggered."""
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    store = BetaStore(conn)
    await store.initialize()
    repo = PaperExecutionRepository(conn)
    await repo.initialize_account(Decimal("20000"))

    symbol = StockSymbol.parse("NSE:TCS")
    now = datetime.now(timezone.utc)
    entry_quote = MarketQuote(symbol, Decimal("3500.00"), now, "YAHOO", 0)
    signal = {
        "id": "sig-tcs-1",
        "symbol": "TCS",
        "exchange": "NSE",
        "strategy": "VCP",
        "price": "3500.00",
        "mode": "PAPER",
        "stop_loss": "3300.00",
        "take_profit": "3800.00",
        "timeframe": "1d",
    }

    service = IndianPaperService(repo, allocation=Decimal("10000"))
    await service.handle_signal(signal, entry_quote, now)
    assert await repo.position_count() == 1

    class MockQuotes:
        def __init__(self, current_price):
            self.quote = MarketQuote(symbol, Decimal(str(current_price)), now, "YAHOO", 0)
        async def get_latest(self, s):
            return self.quote

    # 1. Price at ₹3,600 (holding within range over weeks) -> No exit
    holding_quotes = MockQuotes("3600.00")
    no_exits = await service.evaluate_open_positions(holding_quotes, now)
    assert len(no_exits) == 0

    # 2. Price hits Take Profit at ₹3,850 -> Automated Take Profit Exit
    tp_quotes = MockQuotes("3850.00")
    tp_exits = await service.evaluate_open_positions(tp_quotes, now)
    assert len(tp_exits) == 1
    assert tp_exits[0]["reason"] == "TAKE_PROFIT_HIT"
    assert Decimal(tp_exits[0]["net_pnl"]) > 0

    # Verify position is closed and journaled
    open_positions = await repo.get_open_positions()
    assert len(open_positions) == 0

    async with conn.execute("SELECT COUNT(*) FROM beta_journal") as cursor:
        assert (await cursor.fetchone())[0] == 1

    await conn.close()


@pytest.mark.asyncio
async def test_paper_ratcheted_trailing_stop_and_time_decay_exits():
    """Verify +1R breakeven ratchet, +1.5R monotonic trailing lock-in, and time-decay exit."""
    import json

    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    store = BetaStore(conn)
    await store.initialize()
    repo = PaperExecutionRepository(conn)
    await repo.initialize_account(Decimal("15000"))

    symbol = StockSymbol.parse("NSE:TATASTEEL")
    now = datetime(2026, 11, 2, 5, 0, tzinfo=timezone.utc)
    service = IndianPaperService(repo, allocation=Decimal("1000"), max_holding_days=15)

    # Open position: Entry 100, Initial SL 95 (1R = 5), TP 125
    signal = {
        "id": "sig-trail-1",
        "symbol": "TATASTEEL",
        "exchange": "NSE",
        "strategy": "VCP",
        "price": "100.00",
        "mode": "PAPER",
        "stop_loss": "95.00",
        "take_profit": "125.00",
        "timeframe": "15m",
    }
    await service.handle_signal(signal, MarketQuote(symbol, Decimal("100.00"), now, "TRADINGVIEW", 0), now)

    class QuoteFeed:
        def __init__(self, price: str, ts: datetime):
            self.quote = MarketQuote(symbol, Decimal(price), ts, "TRADINGVIEW", 0)
        async def get_latest(self, _):
            return self.quote

    # 1. Advance to +1R (105.00) -> SL ratchets to fee-adjusted breakeven (100.30)
    t1 = now + timedelta(days=1)
    assert await service.evaluate_open_positions(QuoteFeed("105.00", t1), t1) == []
    meta1 = json.loads((await repo.get_open_positions())[0]["charge_breakdown"])
    assert meta1["stop_loss"] == "100.30"
    assert meta1["trailing_active"] is True

    # 2. Advance to +2R (110.00) -> SL ratchets to 105.00 (110 - 5)
    t2 = now + timedelta(days=2)
    assert await service.evaluate_open_positions(QuoteFeed("110.00", t2), t2) == []
    meta2 = json.loads((await repo.get_open_positions())[0]["charge_breakdown"])
    assert meta2["stop_loss"] == "105.00"

    # 3. Mild pullback to 107.00 -> SL stays monotonic at 105.00 (never lowers)
    t3 = now + timedelta(days=3)
    assert await service.evaluate_open_positions(QuoteFeed("107.00", t3), t3) == []
    meta3 = json.loads((await repo.get_open_positions())[0]["charge_breakdown"])
    assert meta3["stop_loss"] == "105.00"

    # 4. Pullback through ratcheted SL at 104.80 -> closes with TRAILING_STOP_HIT and net profit
    t4 = now + timedelta(days=4)
    exits = await service.evaluate_open_positions(QuoteFeed("104.80", t4), t4)
    assert len(exits) == 1
    assert exits[0]["reason"] == "TRAILING_STOP_HIT"
    assert Decimal(str(exits[0]["net_pnl"])) > 0

    # 5. Stagnant trade held past max_holding_days=15 closes via TIME_DECAY_EXIT
    sym2 = StockSymbol.parse("NSE:NMDC")
    sig2 = {
        "id": "sig-decay-1",
        "symbol": "NMDC",
        "exchange": "NSE",
        "strategy": "NR7",
        "price": "80.00",
        "mode": "PAPER",
        "stop_loss": "74.00",
        "take_profit": "95.00",
    }
    await service.handle_signal(sig2, MarketQuote(sym2, Decimal("80.00"), now, "TRADINGVIEW", 0), now)
    t_expired = now + timedelta(days=16)

    class QuoteFeed2:
        async def get_latest(self, _):
            return MarketQuote(sym2, Decimal("80.50"), t_expired, "TRADINGVIEW", 0)

    decay_exits = await service.evaluate_open_positions(QuoteFeed2(), t_expired)
    assert len(decay_exits) == 1
    assert decay_exits[0]["reason"] == "TIME_DECAY_EXIT"
    await conn.close()


def test_forward_paper_qualification_gate_enforces_200_trades_pf_and_drawdown():
    """Verify Priority 7C gate blocks premature/unprofitable runs and passes valid >=200 runs."""
    from paper.qualification_gate import PaperQualificationGate

    gate = PaperQualificationGate(
        min_closed_trades=200,
        min_profit_factor=Decimal("1.30"),
        max_drawdown_pct=Decimal("10.00"),
    )

    # 1. Empty / early run -> blocked on trade count & profit factor
    early = gate.evaluate([], initial_capital=Decimal("15000"))
    assert early.qualified is False
    assert any("INSUFFICIENT_TRADES" in b for b in early.blockers)

    # 2. 200 trades, 120 wins (+25 INR) & 80 losses (-20 INR) -> PF = 3000/1600 = 1.88, low DD -> QUALIFIED
    passing_rows = [
        {"net_pnl": "25.00" if i % 5 in (0, 1, 2) else "-20.00", "entry_charges": "1.20", "exit_charges": "1.20"}
        for i in range(200)
    ]
    passed = gate.evaluate(passing_rows, initial_capital=Decimal("15000"))
    assert passed.qualified is True
    assert passed.closed_trades == 200
    assert passed.profit_factor >= Decimal("1.30")
    assert passed.max_drawdown_pct <= Decimal("10.00")
    assert passed.blockers == ()

    # 3. 200 trades but severe early losing streak (>10% drawdown on 15,000 = >1,500 loss) -> BLOCKED
    high_dd_rows = (
        [{"net_pnl": "-100.00", "entry_charges": "1.00", "exit_charges": "1.00"} for _ in range(20)]
        + [{"net_pnl": "30.00", "entry_charges": "1.00", "exit_charges": "1.00"} for _ in range(180)]
    )
    dd_blocked = gate.evaluate(high_dd_rows, initial_capital=Decimal("15000"))
    assert dd_blocked.qualified is False
    assert any("MAX_DRAWDOWN_EXCEEDED" in b for b in dd_blocked.blockers)
