"""Fail-closed post-trade learning for Beta stages 8–10."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from typing import Any

import aiosqlite

from learner.safety import CalibrationSafety
from services.learner.scoring import StrategyHealthReport, StrategyHealthScorer


class IndianLearnerService:
    ALLOWED_STRATEGIES = {"STE", "HDA", "VCP", "BBS", "MTB", "NR7", "PPA", "MRB"}

    def __init__(
        self,
        conn: aiosqlite.Connection,
        min_trades: int = 3,
        write_conn: aiosqlite.Connection | None = None,
        telegram_client: Any | None = None,
        scorer: StrategyHealthScorer | None = None,
    ) -> None:
        self.conn = conn
        self.write_conn = write_conn or conn
        self.min_trades = max(1, min_trades)
        self.telegram_client = telegram_client
        self.scorer = scorer or StrategyHealthScorer()

    @staticmethod
    def _validate(row: dict) -> tuple[bool, Decimal | None]:
        if row.get("exchange") not in {"NSE", "BSE"} or row.get("strategy") not in IndianLearnerService.ALLOWED_STRATEGIES:
            return False, None
        try:
            pnl = Decimal(str(row["net_pnl"]))
            timestamp = datetime.fromisoformat(str(row["exit_timestamp"]))
        except (InvalidOperation, ValueError, TypeError, KeyError):
            return False, None
        if not pnl.is_finite() or timestamp.tzinfo is None:
            return False, None
        return True, pnl

    async def run_cycle(self, limit: int = 100) -> dict:
        async with self.conn.execute("SELECT * FROM beta_journal ORDER BY exit_timestamp LIMIT ?", (int(limit),)) as cursor:
            rows = [dict(row) for row in await cursor.fetchall()]
        validated = [(row, self._validate(row)) for row in rows]
        invalid = sum(1 for _, (valid, _) in validated if not valid)
        if invalid:
            return {"status": "FAILED", "stages": [8], "invalid_rows": invalid, "new_audits": 0}
        if len(rows) < self.min_trades:
            return {"status": "INSUFFICIENT_DATA", "stages": [8], "trade_count": len(rows), "invalid_rows": 0, "new_audits": 0}

        pnls_by_strategy: dict[str, list[Decimal]] = defaultdict(list)
        for row, (_, pnl) in validated:
            if pnl is not None:
                pnls_by_strategy[str(row["strategy"])].append(pnl)

        reports_by_strategy: dict[str, StrategyHealthReport] = {}
        calibrations_by_strategy: dict[str, dict[str, str]] = {}
        safety_guard = CalibrationSafety()

        for strat_name in sorted(pnls_by_strategy):
            report = self.scorer.evaluate(strat_name, pnls_by_strategy[strat_name])
            proposal = report.calibration_dict()
            safety = safety_guard.validate(proposal)
            if not safety.accepted:
                return {
                    "status": "REJECTED",
                    "stages": [8, 9],
                    "trade_count": len(rows),
                    "invalid_rows": 0,
                    "new_audits": 0,
                    "reason": safety.code,
                }
            reports_by_strategy[strat_name] = report
            calibrations_by_strategy[strat_name] = proposal

        # Dominant strategy calibration retained on top-level `calibration` key for compatibility
        dominant_strategy = max(
            reports_by_strategy.values(),
            key=lambda r: (r.trade_count, r.strategy),
        ).strategy
        primary_report = reports_by_strategy[dominant_strategy]
        primary_calibration = calibrations_by_strategy[dominant_strategy]

        inserted = 0
        now = datetime.now(timezone.utc).isoformat()
        for row, (_, pnl) in validated:
            strat = str(row["strategy"])
            strat_calibration = calibrations_by_strategy[strat]
            diagnosis = "PROFITABLE_SETUP" if pnl and pnl > 0 else "LOSS_REVIEW"
            cursor = await self.write_conn.execute(
                """INSERT OR IGNORE INTO beta_learning_audit
                (journal_id,strategy,diagnosis,candidate_multiplier,promoted,created_at)
                VALUES(?,?,?,?,?,?)""",
                (row["id"], strat, diagnosis, json.dumps(strat_calibration), 1, now),
            )
            inserted += max(0, cursor.rowcount)
        await self.write_conn.commit()

        for strat_name in sorted(reports_by_strategy):
            rep = reports_by_strategy[strat_name]
            cal = calibrations_by_strategy[strat_name]
            await self.write_conn.execute(
                """INSERT INTO beta_learner_calibrations
                (candidate_json,evidence_json,status,created_at) VALUES(?,?,?,?)""",
                (
                    json.dumps(cal, sort_keys=True),
                    json.dumps(rep.evidence_dict(), sort_keys=True),
                    "PROMOTED",
                    now,
                ),
            )
        await self.write_conn.commit()

        if self.telegram_client and inserted > 0:
            try:
                await self.telegram_client.notify_learning_calibration(
                    strategy=primary_calibration["strategy"],
                    weight_multiplier=float(primary_report.weight_multiplier),
                    threshold=float(primary_report.confluence_threshold),
                    win_rate=float(primary_report.win_rate) * 100.0,
                    trades_count=primary_report.trade_count,
                )
            except Exception:
                pass

        return {
            "status": "COMPLETED",
            "stages": [8, 9, 10],
            "trade_count": len(rows),
            "invalid_rows": 0,
            "new_audits": inserted,
            "calibration": primary_calibration,
            "calibrations": calibrations_by_strategy,
            "health_reports": {k: v.evidence_dict() for k, v in reports_by_strategy.items()},
        }
