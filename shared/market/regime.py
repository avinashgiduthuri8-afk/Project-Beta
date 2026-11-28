"""
Market Regime Detection for Project Beta Indian Equities.

Evaluates top-down macro market regime using benchmark indices (e.g. Nifty 50)
and volatility indicators (India VIX) to dynamically gate strategies, adjust
confluence score thresholds, and calibrate risk exposure.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any

import numpy as np
import pandas as pd

from market.symbols import StockSymbol
from shared.research.indicators import (
    compute_adx,
    compute_ema,
    compute_rsi,
    enrich_candles_df,
)


class MarketRegime(str, Enum):
    BULL_TRENDING = "BULL_TRENDING"
    BEAR_TRENDING = "BEAR_TRENDING"
    SIDEWAYS_CONSOLIDATION = "SIDEWAYS_CONSOLIDATION"
    HIGH_VOLATILITY_DEFENSIVE = "HIGH_VOLATILITY_DEFENSIVE"
    NEUTRAL_UNKNOWN = "NEUTRAL_UNKNOWN"


@dataclass(frozen=True, slots=True)
class MarketRegimeDecision:
    """Immutable market regime classification and strategy policy."""

    regime: MarketRegime
    allowed_strategies: frozenset[str]
    score_threshold_modifier: int
    position_size_multiplier: Decimal
    benchmark_symbol: StockSymbol
    vix_value: float | None = None
    indicators: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def is_defensive(self) -> bool:
        return self.regime == MarketRegime.HIGH_VOLATILITY_DEFENSIVE or len(self.allowed_strategies) == 0

    def is_strategy_allowed(self, strategy_name: str) -> bool:
        return strategy_name.upper() in self.allowed_strategies

    def effective_min_score(self, base_score: int = 85) -> int:
        return max(85, min(95, base_score + self.score_threshold_modifier))


class MarketRegimeDetector:
    """Deterministic, zero-lookahead market regime evaluator for Indian equities."""

    DEFAULT_BENCHMARK = StockSymbol("NSE", "NIFTY50")

    def __init__(
        self,
        benchmark_symbol: StockSymbol | None = None,
        vix_extreme_threshold: float = 22.0,
        vix_elevated_threshold: float = 18.0,
    ) -> None:
        self.benchmark_symbol = benchmark_symbol or self.DEFAULT_BENCHMARK
        self.vix_extreme_threshold = float(vix_extreme_threshold)
        self.vix_elevated_threshold = float(vix_elevated_threshold)

    def evaluate(
        self,
        benchmark_df: pd.DataFrame,
        vix_value: float | None = None,
        timestamp: datetime | None = None,
    ) -> MarketRegimeDecision:
        """Classify benchmark index candles and VIX into a deterministic regime decision."""
        eval_time = timestamp or datetime.now(timezone.utc)
        if eval_time.tzinfo is None:
            eval_time = eval_time.replace(tzinfo=timezone.utc)

        if benchmark_df is None or len(benchmark_df) < 20:
            return MarketRegimeDecision(
                regime=MarketRegime.NEUTRAL_UNKNOWN,
                allowed_strategies=frozenset({"STE", "HDA", "VCP", "BBS", "NR7"}),
                score_threshold_modifier=0,
                position_size_multiplier=Decimal("0.80"),
                benchmark_symbol=self.benchmark_symbol,
                vix_value=vix_value,
                indicators={"reason": "INSUFFICIENT_BENCHMARK_DATA"},
                reason="Benchmark candle history insufficient (<20 bars); operating in neutral fallback mode.",
                timestamp=eval_time,
            )

        df = benchmark_df.copy()
        if "ema_50" not in df.columns or "rsi_14" not in df.columns:
            closes = df["close"].values
            df["ema_21"] = compute_ema(closes, 21)
            df["ema_50"] = compute_ema(closes, 50)
            df["ema_200"] = compute_ema(closes, 200) if len(closes) >= 200 else np.full(len(closes), np.nan)
            df["rsi_14"] = compute_rsi(closes, 14)

        n = len(df)
        i = n - 1

        close = float(df["close"].iloc[i])
        prev_close = float(df["close"].iloc[i - 1]) if i >= 1 else close
        daily_return = (close - prev_close) / prev_close if prev_close > 0 else 0.0

        ema_21 = float(df["ema_21"].iloc[i]) if "ema_21" in df.columns and not np.isnan(df["ema_21"].iloc[i]) else close
        ema_50 = float(df["ema_50"].iloc[i]) if not np.isnan(df["ema_50"].iloc[i]) else close
        ema_200 = float(df["ema_200"].iloc[i]) if "ema_200" in df.columns and not np.isnan(df["ema_200"].iloc[i]) else np.nan
        rsi = float(df["rsi_14"].iloc[i]) if not np.isnan(df["rsi_14"].iloc[i]) else 50.0

        adx = float(df["adx_14"].iloc[i]) if "adx_14" in df.columns and not np.isnan(df["adx_14"].iloc[i]) else 20.0

        indicators_snapshot: dict[str, Any] = {
            "close": round(close, 2),
            "daily_return_pct": round(daily_return * 100, 2),
            "ema_21": round(ema_21, 2),
            "ema_50": round(ema_50, 2),
            "ema_200": round(ema_200, 2) if not np.isnan(ema_200) else None,
            "rsi_14": round(rsi, 2),
            "adx_14": round(adx, 2),
            "vix": round(float(vix_value), 2) if vix_value is not None else None,
        }

        # 1. High Volatility / Defensive Emergency Gate
        is_vix_extreme = vix_value is not None and float(vix_value) >= self.vix_extreme_threshold
        is_crash_drop = daily_return <= -0.02  # single session drop >= 2%

        if is_vix_extreme or is_crash_drop:
            reason = (
                f"Defensive capital preservation active: VIX extreme ({vix_value})"
                if is_vix_extreme
                else f"Defensive capital preservation active: Sharp single-day benchmark selloff ({round(daily_return*100, 2)}%)"
            )
            return MarketRegimeDecision(
                regime=MarketRegime.HIGH_VOLATILITY_DEFENSIVE,
                allowed_strategies=frozenset(),
                score_threshold_modifier=10,
                position_size_multiplier=Decimal("0.0"),
                benchmark_symbol=self.benchmark_symbol,
                vix_value=vix_value,
                indicators=indicators_snapshot,
                reason=reason,
                timestamp=eval_time,
            )

        # Trend and distance metrics
        is_trending = adx >= 22.0
        dist_ema50_pct = (close - ema_50) / ema_50 if ema_50 > 0 else 0.0

        # 2. Bull Trending Regime
        # Benchmark trading clearly above 50 EMA, RSI >= 50, and upward MA alignment
        is_above_trend = close >= ema_50 and (np.isnan(ema_200) or ema_50 >= ema_200 or close >= ema_21)
        if is_above_trend and rsi >= 50.0 and (is_trending or dist_ema50_pct >= 0.01):
            is_vix_elevated = vix_value is not None and float(vix_value) >= self.vix_elevated_threshold
            if is_vix_elevated:
                return MarketRegimeDecision(
                    regime=MarketRegime.BULL_TRENDING,
                    allowed_strategies=frozenset({"VCP", "HDA", "STE"}),
                    score_threshold_modifier=2,
                    position_size_multiplier=Decimal("0.80"),
                    benchmark_symbol=self.benchmark_symbol,
                    vix_value=vix_value,
                    indicators=indicators_snapshot,
                    reason=f"Bullish trend intact above 50 EMA, but elevated VIX ({vix_value}); squeeze strategies suppressed.",
                    timestamp=eval_time,
                )
            return MarketRegimeDecision(
                regime=MarketRegime.BULL_TRENDING,
                allowed_strategies=frozenset({"STE", "HDA", "VCP", "BBS", "NR7"}),
                score_threshold_modifier=0,
                position_size_multiplier=Decimal("1.0"),
                benchmark_symbol=self.benchmark_symbol,
                vix_value=vix_value,
                indicators=indicators_snapshot,
                reason="Benchmark in confirmed uptrend above key moving averages with normal volatility.",
                timestamp=eval_time,
            )

        # 3. Bear Trending Regime
        # Benchmark trading clearly below 50 EMA, EMA21 < EMA50, RSI <= 45, and confirmed downward trend
        is_below_trend = close < ema_50 and ema_21 < ema_50 and (np.isnan(ema_200) or ema_50 <= ema_200)
        if is_below_trend and rsi <= 45.0 and (is_trending or dist_ema50_pct <= -0.015):
            return MarketRegimeDecision(
                regime=MarketRegime.BEAR_TRENDING,
                allowed_strategies=frozenset({"HDA"}),  # Only high-conviction institutional absorption
                score_threshold_modifier=5,  # Higher minimum score required (85 + 5 = 90)
                position_size_multiplier=Decimal("0.50"),
                benchmark_symbol=self.benchmark_symbol,
                vix_value=vix_value,
                indicators=indicators_snapshot,
                reason="Benchmark in confirmed downtrend below 50 EMA. Trend/squeeze breakouts suppressed; high-score institutional absorption (HDA) only.",
                timestamp=eval_time,
            )

        # 4. Sideways Consolidation Regime
        return MarketRegimeDecision(
            regime=MarketRegime.SIDEWAYS_CONSOLIDATION,
            allowed_strategies=frozenset({"HDA", "BBS", "NR7"}),
            score_threshold_modifier=3,  # Minimum score 85 + 3 = 88
            position_size_multiplier=Decimal("0.75"),
            benchmark_symbol=self.benchmark_symbol,
            vix_value=vix_value,
            indicators=indicators_snapshot,
            reason="Benchmark range-bound / consolidating. Volatility compression (BBS/NR7) and absorption (HDA) favored.",
            timestamp=eval_time,
        )
