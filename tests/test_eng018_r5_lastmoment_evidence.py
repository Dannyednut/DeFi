"""DSS-WO-ENG-018-R5 — Last-Moment Evidence Validity and Refresh-Cadence Correction.

Deterministic, offline regressions for the R5 corrections on PR #10 (branch
work/dss-eng-018-economics-integrity, base 02e8945, R4 head 5948506):

  R5-A — price freshness IMMEDIATELY before signing: the exact
         observations ``_final_economics_check`` consumed (preserved in
         ``final_price_evidence``) have their source timestamps
         revalidated against the SAME ``_PRICE_EVIDENCE_MAX_AGE_SECONDS``
         horizon in the executor, after the final check and before
         ``sign_transaction``. Missing, non-finite, future-dated or
         expired timestamps refuse — no replacement prices are fetched
         after the economics have been calculated, enrichment-time prices
         are never resurrected, and the candidate is retained for
         pipeline revalidation. The horizon is unchanged (60s).

  R5-B — refresh scheduling after an overrun: the scheduler runs on a
         fixed deadline grid; a cycle that overruns one or more scheduled
         slots SKIPS them (no immediate catch-up refresh), the next
         refresh starts at the first slot strictly after completion, and
         successive refresh STARTS are never less than ``interval_seconds``
         apart. Slow refreshes/backoffs therefore delay the grid instead
         of bursting API calls; refreshes never overlap. The scheduler
         does NOT claim observations stay younger than the horizon — the
         guarantee lives at the consumption boundary
         (``tvl.token_price_evidence``), which still refuses every stale
         observation and leaves assets unresolved when the on-demand
         refresh fails.

EXECUTE_ONCHAIN is armed inside the harness only; every boundary is mocked.
No signing, no broadcasting, no network.
"""
from __future__ import annotations

import asyncio
import math
import time
import unittest
from unittest.mock import MagicMock, patch

from config import get_chain
import prices
import tvl

from tests.test_eng018_r3_simulation_price_integrity import (
    _ExecutorHarness, _base_opp, ETHEREUM, TOKEN_A, WETH,
)

NATIVE_ADDR = get_chain(ETHEREUM).wrapped_native


# ══════════════════════════════════════════════════════════════════════════════
# R5-A — last-moment evidence validity at the signing boundary
# ══════════════════════════════════════════════════════════════════════════════

class TestLastMomentEvidenceValidity(unittest.TestCase, _ExecutorHarness):
    def setUp(self):
        self.arm()
        self.addCleanup(self.disarm)

    def _install_evidence(self, profit_ts, native_ts):
        """Install per-token pre-sign observations with EXPLICIT source
        timestamps (the mock IS the deterministic eligibility boundary)."""

        def fresh(addr):
            is_native = str(addr).lower() == str(NATIVE_ADDR).lower()
            ts = native_ts if is_native else profit_ts
            return {"price_usd": 3000.0, "source": "binance", "timestamp": ts,
                    "age_seconds": max(0.0, time.time() - ts),
                    "sources": []}

        p = patch("executor.executor.token_price_evidence", side_effect=fresh)
        p.start()
        self.addCleanup(p.stop)

    def _submit_profit_token_opp(self):
        # a profit token DISTINCT from wrapped native — the two assets are
        # revalidated independently
        return _base_opp(validated_mode=1, extra={"root_token": TOKEN_A})

    def test_1_both_observations_fresh_at_signing_proceeds(self):
        now = time.time()
        self._install_evidence(now - 1.0, now - 1.0)
        opp = self._submit_profit_token_opp()
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        self.assertEqual(self.sign.call_count, 1)
        ev = opp.metadata["final_price_evidence"]
        self.assertLess(time.time() - ev["profit_token"]["timestamp"], 60.0)
        self.assertLess(time.time() - ev["native"]["timestamp"], 60.0)

    def test_2_profit_observation_crosses_horizon_before_signing_refused(self):
        """Valid when initially read (age 59s), but the signing-time clock
        (representing the final-check delay) pushes it past 60s — refused
        BEFORE sign_transaction, no replacement prices fetched."""
        t0 = time.time()
        self._install_evidence(t0 - 59.0, t0)          # profit: 59s at read
        opp = self._submit_profit_token_opp()
        with patch("executor.executor.time.time", return_value=t0 + 2.0):
            result = self.executor.submit(opp)         # profit age 61s at signing
        self.assertIsNone(result)
        self.sign.assert_not_called()
        self.build_tx.assert_called()                  # retained for revalidation

    def test_3_native_observation_crosses_horizon_before_signing_refused(self):
        t0 = time.time()
        self._install_evidence(t0, t0 - 59.0)          # native: 59s at read
        opp = self._submit_profit_token_opp()
        with patch("executor.executor.time.time", return_value=t0 + 2.0):
            result = self.executor.submit(opp)         # native age 61s at signing
        self.assertIsNone(result)
        self.sign.assert_not_called()
        self.build_tx.assert_called()

    def test_4_invalid_and_future_timestamps_refused(self):
        now = time.time()
        for bad_profit, bad_native, label in (
                (float("nan"), now, "non-finite NaN (profit)"),
                (float("inf"), now, "non-finite inf (profit)"),
                (now, now + 100.0, "future-dated (native)")):
            with self.subTest(case=label):
                self._install_evidence(bad_profit, bad_native)
                opp = self._submit_profit_token_opp()
                result = self.executor.submit(opp)
                self.assertIsNone(result)
                self.sign.assert_not_called()

    def test_4b_unusable_source_timestamps_never_reach_signature(self):
        """A non-numeric/None source timestamp cannot survive the evidence
        record stamping (float() coercion) — the submission fails closed
        before signing either way; the boolean form stamps as 1.0 and is
        refused by the sign-time revalidation as expired/invalid."""
        now = time.time()
        for bad_profit, bad_native, label in (
                ("not-a-timestamp", now, "non-numeric (profit)"),
                (None, now, "missing timestamp (profit)"),
                (True, now, "boolean timestamp (profit)")):
            with self.subTest(case=label):
                self._install_evidence(bad_profit, bad_native)
                opp = self._submit_profit_token_opp()
                result = self.executor.submit(opp)
                self.assertTrue(result is None or result.outcome == "",
                                f"{label}: expected a refusal, got {result!r}")
                self.sign.assert_not_called()

    def test_5_sign_never_called_when_final_timestamp_check_fails(self):
        t0 = time.time()
        self._install_evidence(t0 - 61.0, t0)          # already expired at signing
        opp = self._submit_profit_token_opp()
        result = self.executor.submit(opp)
        self.assertIsNone(result)
        self.sign.assert_not_called()
        self.relay.assert_not_called()                 # nothing leaves the process


# ══════════════════════════════════════════════════════════════════════════════
# R5-B — refresh scheduling after an overrun
# ══════════════════════════════════════════════════════════════════════════════

def _drive_scheduler(durations, interval=45.0, steps=24):
    """Drive the real refresh loop on a fake monotonic clock.

    Returns (refresh START times on the fake clock, scheduler sleep
    durations > 0). Zero-duration sleep entries are the native fetch's
    ``asyncio.sleep(0)`` yields and are excluded from the scheduler sleep
    list."""
    clock = {"t": 0.0}
    sleeps, starts = [], []
    real_sleep = asyncio.sleep
    state = {"i": 0}

    async def fake_sleep(d):
        sleeps.append(round(d, 6))
        clock["t"] += d
        await real_sleep(0)

    o = prices.PriceOracle.__new__(prices.PriceOracle)
    graph = MagicMock()
    graph.tokens = [WETH]

    async def refresh(tokens):
        starts.append(round(clock["t"], 6))            # this cycle's START
        d = durations[min(state["i"], len(durations) - 1)]
        state["i"] += 1
        if d:
            clock["t"] += d                            # the refresh takes d

    o.refresh_all = refresh
    o._refresh_native_price = lambda: asyncio.sleep(0)

    async def drive():
        with patch("prices.time.monotonic", side_effect=lambda: clock["t"]), \
             patch("prices.asyncio.sleep", side_effect=fake_sleep):
            # start_background_refresh is SYNCHRONOUS and returns the
            # never-finishing loop task — do NOT await it
            task = o.start_background_refresh(graph, interval_seconds=interval)
            for _ in range(steps):
                await real_sleep(0)                    # let the loop step
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(drive())
    return starts, [s for s in sleeps if s > 0]


class TestSchedulerOverrunCorrection(unittest.TestCase):
    def test_1_fast_refresh_retains_expected_wait(self):
        """A 10-second refresh within a 45-second cadence sleeps 35s, then
        the grid continues at exact 45s spacing."""
        starts, sleeps = _drive_scheduler([10.0, 0.0, 0.0, 0.0])
        self.assertEqual(sleeps[0], 35.0)              # 45 − 10
        self.assertEqual(sleeps[1:4], [45.0, 45.0, 45.0])
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        self.assertEqual(diffs[:3], [45.0, 45.0, 45.0])

    def test_2_overrun_skips_missed_slots_no_catchup(self):
        """A 50-second refresh overruns the 45s slot: the missed slot is
        SKIPPED — the next start is the slot at 90s (grid), NOT an
        immediate catch-up at 50s, and the scheduler never sleeps 0 for a
        catch-up cycle."""
        starts, sleeps = _drive_scheduler([50.0, 0.0, 0.0, 0.0])
        self.assertEqual(starts[0], 0.0)
        self.assertEqual(starts[1], 90.0)              # first slot AFTER completion
        self.assertNotEqual(starts[1], 50.0)           # no immediate catch-up
        self.assertEqual(sleeps[0], 40.0)              # 90 − 50 (never 0)
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        self.assertGreaterEqual(diffs[0], 45.0)
        self.assertEqual(diffs[1:3], [45.0, 45.0])

    def test_3_start_spacing_never_below_cadence(self):
        """Mixed fast/slow/overrunning cycles — successive refresh starts
        are never less than the configured interval apart."""
        starts, _ = _drive_scheduler([10.0, 50.0, 0.0, 0.0, 0.0])
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        self.assertEqual(diffs[0], 45.0)               # fast cycle: exact cadence
        self.assertEqual(diffs[1], 90.0)               # overrun skips slot 90? no — 45+45
        self.assertGreaterEqual(diffs[2], 45.0)
        for d in diffs:
            self.assertGreaterEqual(d, 45.0)

    def test_4_horizon_unchanged_and_stale_stays_unresolved_on_refresh_failure(self):
        self.assertEqual(tvl._PRICE_EVIDENCE_MAX_AGE_SECONDS, 60.0)
        self.assertEqual(prices._REFRESH_INTERVAL_SECONDS, 45.0)
        now = 10 ** 9
        o = prices.PriceOracle.__new__(prices.PriceOracle)
        o._cache = {WETH: (3000.0, now - 61.0,
                           {"binance": (3000.0, now - 61.0)})}
        o._wrapped_native = WETH
        o._pending_addrs = set()
        o.refresh_price_sync = lambda a: False         # on-demand refresh fails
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
