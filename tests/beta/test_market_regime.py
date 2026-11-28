"""
Unit tests for Module 04: Market Regime Detection.

Tests classification accuracy across Bull, Bear, Sideways, High Volatility Defensive,
and Neutral fallback regimes for Indian Equities.
"""

from datetime import datetime, timezone
from decimal import Decimal
import numpy as np
import pandas as pd
import pytest

from market.regime import MarketRegime, MarketRegimeDecision, MarketRegimeDetector
from market.symbols import StockSymbol
from shared.research.indicators import compute_adx, enrich_candles_df


def _make_benchmark_candles(
    n: int = 100,
    trend: str = "BULL",
    base_price: float = 20000.0,
    shock_drop_pct: float = 0.0,
) -> pd.DataFrame:
    """Generate synthetic Nifty 50 benchmark candles."""
    np.random.seed(42)
    closes = np.zeros(n)
    closes[0] = base_price

    if trend == "BULL":
        # Steady uptrend with mild noise
        for i in range(1, n):
            closes[i] = closes[i - 1] * (1.0 + np.random.uniform(0.001, 0.005))
    elif trend == "BEAR":
        # Sustained downtrend
        for i in range(1, n):
            closes[i] = closes[i - 1] * (1.0 - np.random.uniform(0.001, 0.006))
    elif trend == "SIDEWAYS":
        # Oscillating range
        for i in range(1, n):
            closes[i] = base_price + 200.0 * np.sin(i / 5.0) + np.random.uniform(-20, 20)
    else:
        # Flat
        closes[:] = base_price

    if shock_drop_pct > 0:
        closes[-1] = closes[-2] * (1.0 - shock_drop_pct)

    highs = closes * 1.005
    lows = closes * 0.995
    opens = closes * 1.001
    volumes = np.full(n, 500000.0)

    df = pd.DataFrame(
        {
            "timestamp": [datetime.now(timezone.utc).isoformat() for _ in range(n)],
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": volumes,
        }
    )
    return enrich_candles_df(df.to_dict("records"))


def test_adx_indicator_computes_valid_finite_values():
    """Verify ADX computation produces bounded finite values between 0 and 100."""
    df = _make_benchmark_candles(n=60, trend="BULL")
    assert "adx_14" in df.columns
    assert "plus_di_14" in df.columns
    assert "minus_di_14" in df.columns

    valid_adx = df["adx_14"].dropna()
    assert len(valid_adx) > 0
    assert (valid_adx >= 0.0).all() and (valid_adx <= 100.0).all()


def test_benchmark_and_vix_provider_symbol_mappings():
    """Verify NIFTY50 and INDIAVIX canonical symbols map to Yahoo and TradingView tickers."""
    from market.public_client import IndianStockPublicClient
    from market.tradingview_client import TradingViewPublicClient

    nifty = StockSymbol("NSE", "NIFTY50")
    vix = StockSymbol("NSE", "INDIAVIX")

    assert IndianStockPublicClient.provider_symbol(nifty) == "^NSEI"
    assert IndianStockPublicClient.provider_symbol(vix) == "^INDIAVIX"
    assert TradingViewPublicClient.provider_ticker(nifty) == "NSE:NIFTY"
    assert TradingViewPublicClient.provider_ticker(vix) == "NSE:INDIAVIX"


def test_bull_trending_regime_allows_all_breakout_strategies():
    """Verify bull market classifies as BULL_TRENDING with 1.0x sizing and zero penalty."""
    detector = MarketRegimeDetector()
    df = _make_benchmark_candles(n=80, trend="BULL")

    decision = detector.evaluate(df, vix_value=14.2)
    assert decision.regime == MarketRegime.BULL_TRENDING
    assert not decision.is_defensive
    assert decision.position_size_multiplier == Decimal("1.0")
    assert decision.score_threshold_modifier == 0
    assert decision.effective_min_score(85) == 85
    assert decision.is_strategy_allowed("VCP")
    assert decision.is_strategy_allowed("HDA")
    assert decision.is_strategy_allowed("BBS")
    assert decision.is_strategy_allowed("NR7")
    assert decision.is_strategy_allowed("STE")


def test_bull_trending_with_elevated_vix_trims_sizing():
    """Verify bull trend with elevated VIX (18-22) trims sizing and tightens score."""
    detector = MarketRegimeDetector()
    df = _make_benchmark_candles(n=80, trend="BULL")

    decision = detector.evaluate(df, vix_value=19.5)
    assert decision.regime == MarketRegime.BULL_TRENDING
    assert decision.position_size_multiplier == Decimal("0.80")
    assert decision.score_threshold_modifier == 2
    assert decision.effective_min_score(85) == 87
    assert decision.is_strategy_allowed("VCP")
    assert decision.is_strategy_allowed("STE")
    assert not decision.is_strategy_allowed("NR7")  # compression setups suppressed under elevated VIX


def test_bear_trending_regime_suppresses_long_breakouts():
    """Verify bear trend suppresses trend/squeeze breakouts (STE/VCP/BBS/NR7) and allows only high-score HDA."""
    detector = MarketRegimeDetector()
    df = _make_benchmark_candles(n=80, trend="BEAR")

    decision = detector.evaluate(df, vix_value=17.0)
    assert decision.regime == MarketRegime.BEAR_TRENDING
    assert not decision.is_defensive
    assert decision.position_size_multiplier == Decimal("0.50")
    assert decision.score_threshold_modifier == 5
    assert decision.effective_min_score(85) == 90
    assert not decision.is_strategy_allowed("VCP")
    assert not decision.is_strategy_allowed("STE")
    assert not decision.is_strategy_allowed("BBS")
    assert not decision.is_strategy_allowed("NR7")
    assert decision.is_strategy_allowed("HDA")


def test_extreme_vix_activates_high_volatility_defensive_mode():
    """Verify VIX >= 22 triggers HIGH_VOLATILITY_DEFENSIVE with zero allowed strategies."""
    detector = MarketRegimeDetector(vix_extreme_threshold=22.0)
    df = _make_benchmark_candles(n=80, trend="BULL")

    decision = detector.evaluate(df, vix_value=24.5)
    assert decision.regime == MarketRegime.HIGH_VOLATILITY_DEFENSIVE
    assert decision.is_defensive
    assert decision.position_size_multiplier == Decimal("0.0")
    assert len(decision.allowed_strategies) == 0
    assert not decision.is_strategy_allowed("VCP")
    assert not decision.is_strategy_allowed("HDA")
    assert "Defensive capital preservation active" in decision.reason


def test_sharp_single_day_crash_triggers_defensive_mode():
    """Verify single-session selloff >= 2.0% triggers defensive emergency gate regardless of VIX."""
    detector = MarketRegimeDetector()
    df = _make_benchmark_candles(n=80, trend="BULL", shock_drop_pct=0.025)

    decision = detector.evaluate(df, vix_value=16.0)
    assert decision.regime == MarketRegime.HIGH_VOLATILITY_DEFENSIVE
    assert decision.is_defensive
    assert decision.position_size_multiplier == Decimal("0.0")
    assert len(decision.allowed_strategies) == 0


def test_sideways_consolidation_prioritizes_compression_and_absorption():
    """Verify range-bound index classifies as SIDEWAYS_CONSOLIDATION with tighter score threshold."""
    detector = MarketRegimeDetector()
    df = _make_benchmark_candles(n=80, trend="SIDEWAYS")

    decision = detector.evaluate(df, vix_value=14.0)
    assert decision.regime == MarketRegime.SIDEWAYS_CONSOLIDATION
    assert decision.position_size_multiplier == Decimal("0.75")
    assert decision.score_threshold_modifier == 3
    assert decision.effective_min_score(85) == 88
    assert decision.is_strategy_allowed("HDA")
    assert decision.is_strategy_allowed("BBS")
    assert decision.is_strategy_allowed("NR7")
    assert not decision.is_strategy_allowed("STE")
    assert not decision.is_strategy_allowed("VCP")


def test_insufficient_benchmark_candles_falls_back_to_neutral_unknown():
    """Verify short candle histories (<20 bars) fail-safe to NEUTRAL_UNKNOWN without crashing."""
    detector = MarketRegimeDetector()
    df = _make_benchmark_candles(n=10, trend="BULL")

    decision = detector.evaluate(df, vix_value=15.0)
    assert decision.regime == MarketRegime.NEUTRAL_UNKNOWN
    assert not decision.is_defensive
    assert decision.position_size_multiplier == Decimal("0.80")
    assert decision.score_threshold_modifier == 0
    assert "INSUFFICIENT_BENCHMARK_DATA" in decision.indicators.get("reason", "")


class FakeRegimeProvider:
    def __init__(self, stock_quote, stock_candles, benchmark_candles, vix_quote=None):
        self.stock_quote = stock_quote
        self.stock_candles = stock_candles
        self.benchmark_candles = benchmark_candles
        self.vix_quote = vix_quote

    async def get_quote(self, symbol):
        if "INDIAVIX" in symbol.canonical:
            return self.vix_quote
        return self.stock_quote

    async def get_candles(self, symbol, timeframe, limit):
        if "NIFTY50" in symbol.canonical:
            return self.benchmark_candles[-limit:]
        return self.stock_candles[-limit:]

    async def close(self):
        pass


@pytest.mark.asyncio
async def test_scanner_with_defensive_regime_rejects_candidates_with_audit_code():
    """Verify scanner rejects candidates when market regime is in defensive mode."""
    import aiosqlite
    from core.repository.beta_store import BetaStore
    from market.models import MarketQuote
    from scanner.indian_service import IndianScannerService

    now = datetime(2026, 10, 9, 5, 0, tzinfo=timezone.utc)
    symbol = StockSymbol.parse("NSE:TATASTEEL")
    quote = MarketQuote(symbol, Decimal("140.0"), now, "TRADINGVIEW", 0)
    stock_candles = [
        {"timestamp": int(now.timestamp() * 1000) + i * 60_000, "open": 130 + i,
         "high": 132 + i, "low": 129 + i, "close": 131 + i, "volume": 1_000_000}
        for i in range(50)
    ]
    benchmark_df = _make_benchmark_candles(n=80, trend="BULL")
    benchmark_candles = benchmark_df[["open", "high", "low", "close", "volume"]].to_dict("records")
    vix_quote = MarketQuote(StockSymbol("NSE", "INDIAVIX"), Decimal("24.5"), now, "TRADINGVIEW", 0)

    provider = FakeRegimeProvider(quote, stock_candles, benchmark_candles, vix_quote)
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    store = BetaStore(conn)
    await store.initialize()

    detector = MarketRegimeDetector()
    scanner = IndianScannerService(
        provider,
        store,
        [symbol],
        clock=lambda: now,
        regime_detector=detector,
    )

    result = await scanner.poll()
    assert result["qualified"] == 0
    assert any(rej["code"] == "REGIME_DEFENSIVE" for rej in result["rejections"])
    assert result["regime"]["regime"] == MarketRegime.HIGH_VOLATILITY_DEFENSIVE.value
    await conn.close()


@pytest.mark.asyncio
async def test_scanner_with_bull_regime_allows_qualification_and_bear_blocks_ste():
    """Verify scanner qualifies STE signal in BULL_TRENDING but blocks STE in BEAR_TRENDING."""
    import aiosqlite
    from core.repository.beta_store import BetaStore
    from market.models import MarketQuote
    from scanner.indian_service import IndianScannerService

    now = datetime(2026, 10, 9, 5, 0, tzinfo=timezone.utc)
    symbol = StockSymbol.parse("NSE:RELIANCE")
    quote = MarketQuote(symbol, Decimal("110.0"), now, "TRADINGVIEW", 0)
    # 20-bar rising series triggers STE cleanly (and does NOT trigger HDA which needs >= 40 bars)
    stock_candles = [
        {"timestamp": int(now.timestamp() * 1000) + i * 60_000, "open": 90 + i,
         "high": 92 + i, "low": 89 + i, "close": 91 + i, "volume": 1_000_000}
        for i in range(20)
    ]

    # 1. Bull regime -> STE qualifies
    bull_df = _make_benchmark_candles(n=80, trend="BULL")
    bull_candles = bull_df[["open", "high", "low", "close", "volume"]].to_dict("records")
    vix_quote = MarketQuote(StockSymbol("NSE", "INDIAVIX"), Decimal("14.0"), now, "TRADINGVIEW", 0)

    conn_bull = await aiosqlite.connect(":memory:")
    conn_bull.row_factory = aiosqlite.Row
    store_bull = BetaStore(conn_bull)
    await store_bull.initialize()

    scanner_bull = IndianScannerService(
        FakeRegimeProvider(quote, stock_candles, bull_candles, vix_quote),
        store_bull,
        [symbol],
        clock=lambda: now,
        regime_detector=MarketRegimeDetector(),
    )
    res_bull = await scanner_bull.poll()
    assert res_bull["regime"]["regime"] == MarketRegime.BULL_TRENDING.value
    assert res_bull["qualified"] == 1
    await conn_bull.close()

    # 2. Bear regime -> STE is filtered out by regime policy
    bear_df = _make_benchmark_candles(n=80, trend="BEAR")
    bear_candles = bear_df[["open", "high", "low", "close", "volume"]].to_dict("records")

    conn_bear = await aiosqlite.connect(":memory:")
    conn_bear.row_factory = aiosqlite.Row
    store_bear = BetaStore(conn_bear)
    await store_bear.initialize()

    scanner_bear = IndianScannerService(
        FakeRegimeProvider(quote, stock_candles, bear_candles, vix_quote),
        store_bear,
        [symbol],
        clock=lambda: now,
        regime_detector=MarketRegimeDetector(),
    )
    res_bear = await scanner_bear.poll()
    assert res_bear["regime"]["regime"] == MarketRegime.BEAR_TRENDING.value
    assert res_bear["qualified"] == 0
    assert any(rej["code"] == "LOW_CONFLUENCE" for rej in res_bear["rejections"])
    await conn_bear.close()
