import unittest

from agents.market_intelligence import MarketIntelligenceAgent
from agents.risk_manager import RiskManagerAgent
from agents.strategy import StrategyAgent
from agents.contracts import TradeAction


class DeterministicAgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_market_intelligence_uses_supplied_candles_only(self):
        candles = [
            {"close": 100 + i, "high": 101 + i, "low": 99 + i}
            for i in range(20)
        ]
        finding = await MarketIntelligenceAgent().analyse(
            "BTC/USD",
            {"last": 119, "bid": 118.9, "ask": 119.1, "change_percent": 2.0},
            candles,
        )
        self.assertEqual(finding.agent, "market_intelligence")
        self.assertTrue(finding.evidence)
        self.assertFalse(finding.warnings)

    async def test_risk_manager_is_advisory_and_reports_atr(self):
        finding = await RiskManagerAgent().assess(
            "BTC/USD",
            {"last": 100},
            {"atr": 1.5},
            {"daily_loss_pct": 0, "drawdown_pct": 0, "open_positions": 0},
        )
        self.assertEqual(finding.agent, "risk_manager")
        self.assertTrue(any("ATR" in item for item in finding.evidence))

    async def test_strategy_holds_when_risk_or_market_inputs_have_warnings(self):
        proposal = await StrategyAgent().propose(
            {"warnings": []},
            {"signal": "BUY", "trend": "uptrend", "atr": 1, "rsi_14": 55},
            {"warnings": ["Volatility is elevated."]},
        )
        self.assertEqual(proposal.action, TradeAction.HOLD)

    async def test_strategy_uses_deterministic_technical_signal(self):
        proposal = await StrategyAgent().propose(
            {"warnings": [], "evidence": ["Momentum positive"]},
            {"signal": "BUY", "trend": "uptrend", "atr": 1, "rsi_14": 55, "evidence": ["EMA fast above slow"]},
            {"warnings": []},
        )
        self.assertEqual(proposal.action, TradeAction.BUY)
        self.assertGreaterEqual(proposal.confidence, 0.6)


if __name__ == "__main__":
    unittest.main()
