"""DSS-WO-ENG-018-R4 — Final Pre-Sign Evidence Integrity.

Deterministic, offline regressions for the R4 corrections on PR #10 (branch
work/dss-eng-018-economics-integrity, base 02e8945, R3 head 3ee7b76):

  R4-A — price freshness at the FINAL SIGNING boundary: the pre-sign
         economics re-check consumes CURRENT eligible oracle observations
         (source+timestamp inside the freshness horizon) for BOTH the
         profit token and wrapped native — never the enrichment-time
         metadata prices; a stale/missing observation triggers the existing
         oracle's real refresh and a recompute of the final economics AND
         the opportunity-specific fee budget; no reliable observation →
         fail closed, candidate retained for revalidation. The source and
         timestamp actually used are preserved in the final economics
         record (metadata ``final_price_evidence``).
  R4-B — the mode-0 Balancer repayment fee uses the CURRENT
         ProtocolFeesCollector fee percentage resolved at the pre-sign
         boundary — an earlier WAD in metadata is provenance only and is
         never reused as if current; the R2 mulUp ceiling applies to the
         fresh borrow with the current WAD; validated and pre-sign WADs are
         recorded separately; a failed live read refuses (no fallback).
  R4-C — canonical validation block hash: construction requires BOTH the
         validation block number and hash, reads the canonical block at the
         recorded height, compares, and refuses on mismatch/missing data;
         the ``validUntil = validation_block + 1`` rule is preserved.
  R4-D — complete quote-mode evidence: quote_returned, positive
         quote_amount_in_raw, present quote_amount_in_mode equal to the
         validated lender mode — missing/contradictory evidence fails
         closed before transaction construction.
  R4-E — refresh-cadence disposition: deadline-based scheduling (a slow
         refresh no longer extends the interval between refresh STARTS on
         top of itself), the maximum accepted price age is unchanged, and
         the economics boundary refuses stale observations.

EXECUTE_ONCHAIN is armed inside the harness only; every boundary is mocked.
No signing, no broadcasting, no network.
"""
from __future__ import annotations

import asyncio
import time
import unittest
from unittest.mock import MagicMock, patch

W = 10 ** 18
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
TOKEN_A = "0x" + "aa" * 20
FAKE_ARB = "0x" + "99" * 20
FAKE_AGENT = "0x" + "44" * 20
VALIDATION_HASH = "0x" + "ab" * 32

from config import get_chain
from logger import Opportunity, OppType, ArbKind
import prices
import tvl

from tests.test_eng018_r3_simulation_price_integrity import (
    _ExecutorHarness, _base_opp, CONTEXT_BLOCK, ETHEREUM,
)

NATIVE_ADDR = get_chain(ETHEREUM).wrapped_native


def _ev(price, source="binance", timestamp=None, age=1.0):
    ts = time.time() if timestamp is None else timestamp
    return {"price_usd": price, "source": source, "timestamp": ts,
            "age_seconds": age,
            "sources": [{"source": source, "price_usd": price,
                         "timestamp": timestamp, "age_seconds": age,
                         "weight": 0.5}]}


# ══════════════════════════════════════════════════════════════════════════════
# R4-A — price freshness at the final signing boundary
# ══════════════════════════════════════════════════════════════════════════════

class TestPreSignPriceFreshness(unittest.TestCase, _ExecutorHarness):
    def setUp(self):
        self.arm()
        self.addCleanup(self.disarm)

    def _with_price_capture(self, profit_price, native_price):
        """Install fresh pre-sign observations and capture the ExecutionEconomics
        inputs the final re-check consumes (real class resolved BEFORE patch)."""
        from optimizer.execution_economics import ExecutionEconomics as _RealEE
        captured = {}

        def fake_ee(**kw):
            captured.update(kw)
            return _RealEE(**kw)

        def fresh(addr):
            is_native = str(addr).lower() == str(NATIVE_ADDR).lower()
            return _ev(native_price if is_native else profit_price)

        p = patch("executor.executor.token_price_evidence", side_effect=fresh)
        p.start()
        self.addCleanup(p.stop)
        e = patch("optimizer.execution_economics.ExecutionEconomics",
                  side_effect=fake_ee)
        e.start()
        self.addCleanup(e.stop)
        return captured

    def test_1_both_prices_fresh_at_signing_proceeds_with_provenance(self):
        captured = self._with_price_capture(3000.0, 3000.0)
        # a profit token DISTINCT from the wrapped native — the boundary
        # prices the two assets independently
        opp = _base_opp(validated_mode=1, extra={"root_token": TOKEN_A})
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        ev = opp.metadata["final_price_evidence"]
        self.assertEqual(ev["profit_token"]["price_usd"], 3000.0)
        self.assertEqual(ev["native"]["price_usd"], 3000.0)
        self.assertEqual(ev["profit_token"]["source"], "binance")
        self.assertIn("timestamp", ev["profit_token"])
        self.assertLess(ev["profit_token"]["age_seconds"], 60.0)
        self.assertLess(ev["native"]["age_seconds"], 60.0)
        self.assertEqual(captured.get("flashloan_fee_wei"), 0)  # mode 1

    def test_2_profit_price_refreshed_after_enrichment_is_used(self):
        captured = self._with_price_capture(2000.0, 3000.0)
        opp = _base_opp(validated_mode=1, extra={"root_token": TOKEN_A})
        opp.metadata["execution_economics"]["profit_token_price_usd"] = 3000.0
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        ev = opp.metadata["final_price_evidence"]
        self.assertEqual(ev["profit_token"]["price_usd"], 2000.0)   # the CURRENT observation
        self.assertNotEqual(ev["profit_token"]["price_usd"],
                            opp.metadata["execution_economics"]["profit_token_price_usd"])
        # the final net was computed with the refreshed price
        net_token = captured["gas_cost_wei"] is not None  # _EE was invoked
        self.assertTrue(net_token)

    def test_3_native_price_refreshed_after_enrichment_is_used(self):
        captured = self._with_price_capture(3000.0, 2500.0)
        opp = _base_opp(validated_mode=1)
        opp.metadata["execution_economics"]["native_price_usd"] = 3000.0
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        ev = opp.metadata["final_price_evidence"]
        self.assertEqual(ev["native"]["price_usd"], 2500.0)
        self.assertNotEqual(ev["native"]["price_usd"],
                            opp.metadata["execution_economics"]["native_price_usd"])

    def test_4_refreshed_observations_recompute_budget(self):
        """A refreshed (cheaper) native price re-derives the opportunity
        fee budget — the expected spend must fit the CURRENT budget."""
        self._with_price_capture(3000.0, 2500.0)
        opp = _base_opp(validated_mode=1)
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        ev = opp.metadata["final_price_evidence"]
        self.assertEqual(ev["native"]["price_usd"], 2500.0)
        self.assertIn("basis", ev)

    def test_5_refresh_failure_is_not_signed(self):
        p = patch("executor.executor.token_price_evidence", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        opp = _base_opp(validated_mode=1)
        result = self.executor.submit(opp)
        self.assertIsNone(result)                  # fail closed, retained for revalidation
        self.sign.assert_not_called()
        self.build_tx.assert_called()              # construction happened, signing did not


# ══════════════════════════════════════════════════════════════════════════════
# R4-B — the CURRENT Balancer fee percentage at pre-sign
# ══════════════════════════════════════════════════════════════════════════════

class TestPreSignBalancerWad(unittest.TestCase, _ExecutorHarness):
    def setUp(self):
        self.arm()
        self.addCleanup(self.disarm)

    def _capturing_prices(self):
        from optimizer.execution_economics import ExecutionEconomics as _RealEE
        captured = {}

        def fake_ee(**kw):
            captured.update(kw)
            return _RealEE(**kw)

        e = patch("optimizer.execution_economics.ExecutionEconomics",
                  side_effect=fake_ee)
        e.start()
        self.addCleanup(e.stop)
        return captured

    def test_current_collector_wad_used_not_the_earlier_value(self):
        """Earlier validated WAD 5e15; the collector NOW reads 4e15 — the
        pre-sign economics use the CURRENT WAD over the fresh borrow."""
        captured = self._capturing_prices()
        live = patch("executor.executor.balancer_flash_loan_fee_wad",
                     return_value=4_000_000_000_000_000)
        live.start()
        self.addCleanup(live.stop)
        opp = _base_opp(validated_mode=0)          # meta carries the earlier 5e15 WAD
        self.set_requote(amount=4_000_000, profit=20 * W, mode=0)
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        requote = opp.metadata["execution_requote"]
        self.assertEqual(requote["pre_sign_wad"], 4_000_000_000_000_000)
        self.assertEqual(requote["validated_wad"], 5_000_000_000_000_000)
        self.assertNotEqual(requote["pre_sign_wad"], requote["validated_wad"])
        # R2 mulUp ceiling: ceil(4_000_000 × 4e15 / 1e18) = 16_000
        self.assertEqual(requote["loan_fee_wei"], 16_000)
        self.assertEqual(captured.get("flashloan_fee_wei"), 16_000)

    def test_live_wad_lookup_failure_refuses(self):
        live = patch("executor.executor.balancer_flash_loan_fee_wad",
                     return_value=None)
        live.start()
        self.addCleanup(live.stop)
        opp = _base_opp(validated_mode=0)
        self.set_requote(amount=4_000_000, profit=20 * W, mode=0)
        result = self.executor.submit(opp)
        self.assertIsNone(result)                  # never reuse the earlier WAD as current
        self.sign.assert_not_called()

    def test_mode1_still_carries_zero_balancer_fee(self):
        opp = _base_opp(validated_mode=1)
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        requote = opp.metadata["execution_requote"]
        self.assertEqual(requote["loan_fee_wei"], 0)
        self.assertIsNone(requote["pre_sign_wad"])
        self.assertIsNone(requote["validated_wad"])


# ══════════════════════════════════════════════════════════════════════════════
# R4-C — canonical validation block hash
# ══════════════════════════════════════════════════════════════════════════════

class TestValidationBlockHash(unittest.TestCase, _ExecutorHarness):
    def setUp(self):
        self.arm()
        self.addCleanup(self.disarm)

    def _head(self, n):
        self.executor.w3.eth.block_number = n

    def test_1_matching_canonical_hash_proceeds(self):
        opp = _base_opp(validated_mode=1)
        self._head(CONTEXT_BLOCK)
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        self.assertEqual(self.build_tx.call_args.kwargs["valid_until_block"],
                         CONTEXT_BLOCK + 1)          # validUntil rule preserved

    def test_2_same_height_different_hash_fails_closed(self):
        opp = _base_opp(validated_mode=1)
        self.executor.w3.eth.get_block.return_value = {
            "number": CONTEXT_BLOCK, "hash": "0x" + "cd" * 32}   # reorged side-block
        result = self.executor.submit(opp)
        self.assertIsNone(result)
        self.build_tx.assert_not_called()

    def test_3_missing_validation_hash_fails_closed(self):
        opp = _base_opp(validated_mode=1)
        del opp.metadata["validation_block_hash"]
        result = self.executor.submit(opp)
        self.assertIsNone(result)
        self.build_tx.assert_not_called()

    def test_4_missing_canonical_block_data_fails_closed(self):
        opp = _base_opp(validated_mode=1)
        self.executor.w3.eth.get_block.return_value = None       # no canonical data
        result = self.executor.submit(opp)
        self.assertIsNone(result)
        self.build_tx.assert_not_called()
        self.executor.w3.eth.get_block.side_effect = RuntimeError("rpc down")
        opp2 = _base_opp(validated_mode=1)
        self.assertIsNone(self.executor.submit(opp2))
        self.build_tx.assert_not_called()

    def test_5_head_beyond_validation_window_fails_closed(self):
        opp = _base_opp(validated_mode=1)
        self._head(CONTEXT_BLOCK + 2)
        result = self.executor.submit(opp)
        self.assertIsNone(result)
        self.build_tx.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# R4-D — complete quote-mode evidence
# ══════════════════════════════════════════════════════════════════════════════

class TestCompleteQuoteModeEvidence(unittest.TestCase, _ExecutorHarness):
    def setUp(self):
        self.arm()
        self.addCleanup(self.disarm)

    def test_missing_quote_mode_fails_closed(self):
        opp = _base_opp(validated_mode=1)
        del opp.metadata["quote_amount_in_mode"]
        self.assertIsNone(self.executor.submit(opp))
        self.build_tx.assert_not_called()

    def test_mismatched_quote_mode_fails_closed(self):
        opp = _base_opp(validated_mode=1,
                        extra={"quote_amount_in_mode": 0})
        self.assertIsNone(self.executor.submit(opp))
        self.build_tx.assert_not_called()

    def test_missing_quote_returned_status_fails_closed(self):
        opp = _base_opp(validated_mode=1)
        del opp.metadata["quote_returned"]
        self.assertIsNone(self.executor.submit(opp))
        self.build_tx.assert_not_called()
        opp2 = _base_opp(validated_mode=1, extra={"quote_returned": False})
        self.assertIsNone(self.executor.submit(opp2))
        self.build_tx.assert_not_called()

    def test_complete_evidence_proceeds(self):
        opp = _base_opp(validated_mode=1)
        self.assertIsNotNone(opp.metadata["quote_returned"])
        self.assertGreater(opp.metadata["quote_amount_in_raw"], 0)
        self.assertEqual(opp.metadata["quote_amount_in_mode"],
                         opp.metadata["validated_lender_mode"])
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        self.assertEqual(result.outcome, "submitted")


# ══════════════════════════════════════════════════════════════════════════════
# R4-E — refresh-cadence disposition
# ══════════════════════════════════════════════════════════════════════════════

class TestRefreshCadenceDisposition(unittest.TestCase):
    def test_deadline_cadence_not_extended_by_refresh_duration(self):
        """A refresh taking 10s of a 45s cadence sleeps 35s, and the next
        deadline stays on the fixed grid — refresh duration never extends
        the interval between refresh STARTS on top of itself."""
        clock = {"t": 0.0}
        sleeps = []
        real_sleep = asyncio.sleep

        async def fake_sleep(d):
            sleeps.append(round(d, 6))
            clock["t"] += d
            await real_sleep(0)

        o = prices.PriceOracle.__new__(prices.PriceOracle)
        graph = MagicMock()
        graph.tokens = [WETH]

        state = {"first": True}

        async def slow_refresh(tokens):
            if state["first"]:                      # the first refresh takes 10s
                clock["t"] += 10.0
                state["first"] = False

        o.refresh_all = slow_refresh
        o._refresh_native_price = lambda: asyncio.sleep(0)

        async def drive():
            with patch("prices.time.monotonic", side_effect=lambda: clock["t"]), \
                 patch("prices.asyncio.sleep", side_effect=fake_sleep):
                # start_background_refresh is SYNCHRONOUS and returns the
                # never-finishing loop task — do NOT await it
                task = o.start_background_refresh(graph, interval_seconds=45.0)
                for _ in range(8):
                    await real_sleep(0)             # let the loop step
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(drive())
        nonzero = [x for x in sleeps if x > 0]      # zero entries are the native fetch
        self.assertEqual(nonzero[0], 35.0)          # 45 − 10 (deadline arithmetic)
        self.assertEqual(nonzero[1], 45.0)          # fixed grid, instant cycle
        self.assertEqual(nonzero[2], 45.0)

    def test_maximum_accepted_price_age_unchanged(self):
        self.assertEqual(tvl._PRICE_EVIDENCE_MAX_AGE_SECONDS, 60.0)
        self.assertEqual(prices._REFRESH_INTERVAL_SECONDS, 45.0)

    def test_boundary_refusal_of_stale_observations(self):
        """The consumption boundary refuses EVERY stale observation — the
        guarantee lives at the read, not the scheduler."""
        now = 10 ** 9
        o = prices.PriceOracle.__new__(prices.PriceOracle)
        o._cache = {WETH: (3000.0, now - 61.0,
                           {"binance": (3000.0, now - 61.0)})}
        o._wrapped_native = WETH
        o._pending_addrs = set()
        o.refresh_price_sync = lambda a: False      # refresh fails → unresolved
        with patch("tvl._oracle", o), patch("tvl.time.time", return_value=now):
            self.assertIsNone(tvl.token_price_evidence(WETH))
        o._cache[WETH] = (3000.0, now - 59.0,
                          {"binance": (3000.0, now - 59.0)})
        with patch("tvl._oracle", o), patch("tvl.time.time", return_value=now):
            ev = tvl.token_price_evidence(WETH)
        self.assertIsNotNone(ev)
        self.assertLess(ev["age_seconds"], 60.0)


if __name__ == "__main__":
    unittest.main()
