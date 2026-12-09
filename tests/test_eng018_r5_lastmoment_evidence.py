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

def _drive_scheduler(durations, interval=45.0, steps=24, wake_delays=None):
    """Drive the real refresh loop on a fake monotonic clock.

    ``wake_delays`` (R6 + R7): one entry per POSITIVE sleep request — the
    fake clock advances by (requested + delay) for that sleep, simulating
    an event loop that resumes late (delay > 0) or, for a NEGATIVE entry,
    slightly EARLY from ``asyncio.sleep`` (the event loop's delayed-callback
    mechanism may execute timers up to one monotonic-clock resolution
    early). The advance is clamped at 0 so the fake clock never moves
    backward. Entries are consumed in request order across ALL positive
    sleeps (the scheduler's grid sleep and the actual-start floor hold,
    including its re-waits); ``asyncio.sleep(0)`` yields from the native
    fetch consume nothing. With ``None`` the clock advances by exactly the
    requested amount (R5 behaviour).

    Returns (refresh START times on the fake clock, requested sleep
    durations > 0). Zero-duration sleep entries are the native fetch's
    ``asyncio.sleep(0)`` yields and are excluded from the sleep list."""
    clock = {"t": 0.0}
    sleeps, starts = [], []
    real_sleep = asyncio.sleep
    state = {"i": 0}
    delay_iter = iter(wake_delays or [])

    async def fake_sleep(d):
        delay = next(delay_iter, 0.0) if d > 0 else 0.0
        sleeps.append(round(d, 6))                     # REQUESTED duration
        clock["t"] += max(0.0, d + delay)              # actual wake-up (never backward)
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


# ══════════════════════════════════════════════════════════════════════════════
# R6-A — minimum refresh start spacing under scheduler (wake-up) delay
# ══════════════════════════════════════════════════════════════════════════════

class TestVariableWakeupSpacing(unittest.TestCase):
    """R6 regressions on the REAL ``start_background_refresh`` loop: the
    fake clock injects event-loop wake-up delays after each positive sleep
    request, so every start time below is the ACTUAL clock at which the
    refresh began."""

    def test_1_work_order_scenario_late_wake_held_to_actual_start_floor(self):
        """Refresh 1 starts at 0 and takes 10s; the 35s wait resumes late
        at 45.5; refresh 2 (instant) starts at 45.5. The next nominal
        deadline is 90 but the loop resumes at 90.1 — the refresh must NOT
        start there (44.6s after the previous start): the actual-start
        floor holds it until at least 90.5."""
        starts, sleeps = _drive_scheduler(
            [10.0, 0.0, 0.0, 0.0, 0.0],
            wake_delays=[0.5, 0.1, 0.0, 0.2, 0.3, 0.15], steps=30)
        self.assertEqual(starts[0], 0.0)
        self.assertEqual(starts[1], 45.5)              # late wake, floor already met
        self.assertEqual(sleeps[1], 44.5)              # requested wait to nominal 90
        self.assertNotEqual(starts[2], 90.1)           # never 44.6s after 45.5
        self.assertGreaterEqual(starts[2], 90.5)       # held to the actual-start floor
        self.assertEqual(starts[2], 90.5)              # (guard delay 0 → exactly 90.5)
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        for d in diffs:
            self.assertGreaterEqual(d, 45.0)

    def test_2_50s_overrun_still_skips_missed_slot(self):
        """A 50-second refresh overruns the 45s slot: the missed slot is
        skipped (no catch-up at 50s); the next start is the slot at 90s."""
        starts, sleeps = _drive_scheduler([50.0, 0.0, 0.0, 0.0], steps=30)
        self.assertEqual(starts[0], 0.0)
        self.assertEqual(starts[1], 90.0)              # slot 45 skipped
        self.assertNotEqual(starts[1], 50.0)           # no immediate catch-up
        self.assertEqual(sleeps[0], 40.0)              # 90 − 50, never 0
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        self.assertGreaterEqual(diffs[0], 45.0)

    def test_3_multi_slot_overrun_skips_all_missed_slots(self):
        """A 100-second refresh overruns BOTH the 45s and 90s slots: both
        are skipped; the next start is the slot at 135s — one refresh, no
        back-to-back catch-up pair for the two missed slots."""
        starts, sleeps = _drive_scheduler([100.0, 0.0, 0.0, 0.0], steps=30)
        self.assertEqual(starts[0], 0.0)
        self.assertEqual(starts[1], 135.0)             # slots 45 AND 90 skipped
        self.assertEqual(sleeps[0], 35.0)              # 135 − 100 (never 0)
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        self.assertGreaterEqual(diffs[0], 45.0)
        self.assertEqual(diffs[1:3], [45.0, 45.0])

    def test_4_mixed_durations_and_variable_wakeups_never_shrink_spacing(self):
        """Fast, overrunning and instant cycles with varying wake-up
        delays — successive ACTUAL start times never drop below the
        configured interval, and no slot fires early."""
        starts, _ = _drive_scheduler(
            [10.0, 50.0, 0.0, 10.0, 0.0, 0.0],
            wake_delays=[0.5, 0.1, 0.3, 0.2, 0.0, 0.4, 0.05, 0.6], steps=40)
        self.assertGreaterEqual(len(starts), 6)
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        for d in diffs:
            self.assertGreaterEqual(d, 45.0)
        # exact invariants from the deterministic trace
        self.assertEqual(diffs[0], 45.5)               # 0 → 45.5 (0.5s late wake)
        self.assertEqual(diffs[1], 89.6)               # 45.5 → 135.1 (50s overrun skips slot 90)
        self.assertEqual(diffs[2], 45.2)               # 135.1 → 180.3 (0.3s late wake)
        self.assertEqual(diffs[3], 45.0)               # 180.3 → 225.3 (held 0.1s by the floor)

    def test_5_no_catchup_bursts_no_overlap(self):
        """Exactly one refresh per recorded start, starts strictly
        increasing (sequential loop — a refresh always completes before
        the next begins), and no back-to-back starts closer than the
        cadence even under late wakes."""
        for durations, delays in (
                ([10.0, 50.0, 0.0, 0.0], [0.5, 0.1, 0.3, 0.2, 0.4]),
                ([100.0, 0.0, 10.0, 0.0], [0.9, 0.05, 0.7, 0.1])):
            starts, _ = _drive_scheduler(durations, wake_delays=delays, steps=40)
            self.assertGreaterEqual(len(starts), 4)
            diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
            for d in diffs:
                self.assertGreaterEqual(d, 45.0)       # no burst
            self.assertTrue(all(b > a for a, b in zip(starts, starts[1:])))  # no overlap

    def test_6_horizon_unchanged_and_stale_stays_unresolved_on_refresh_failure(self):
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
            self.assertIsNone(tvl.token_price_evidence(WETH))   # stays unresolved
        o._cache[WETH] = (3000.0, now - 59.0,
                          {"binance": (3000.0, now - 59.0)})
        with patch("tvl._oracle", o), patch("tvl.time.time", return_value=now):
            ev = tvl.token_price_evidence(WETH)
        self.assertIsNotNone(ev)
        self.assertLess(ev["age_seconds"], 60.0)


# ══════════════════════════════════════════════════════════════════════════════
# R7-A — floor wake recheck: asyncio.sleep may return EARLY (event-loop
# delayed-callback timers can fire up to one monotonic-clock resolution
# early), so the floor wait re-reads the clock after EVERY sleep
# ══════════════════════════════════════════════════════════════════════════════

class TestFloorWakeRecheck(unittest.TestCase):
    """R7 regressions on the REAL ``start_background_refresh`` loop: the
    fake clock injects EARLY (negative entries) as well as late wake-ups
    per positive sleep, so no single sleep return is trusted as proof the
    actual-start floor has been reached."""

    def test_1_r6_late_wakeup_scenario_still_held_to_90_5(self):
        """The existing R6 late-wakeup scenario is unchanged: refresh 1 at
        0 (10s), 35s wait resuming at 45.5, refresh 2 (instant) at 45.5,
        nominal 90 resuming at 90.1 — the refresh starts no earlier than
        90.5."""
        starts, sleeps = _drive_scheduler(
            [10.0, 0.0, 0.0, 0.0, 0.0],
            wake_delays=[0.5, 0.1, 0.0, 0.2, 0.3, 0.15], steps=30)
        self.assertEqual(starts[1], 45.5)
        self.assertGreaterEqual(starts[2], 90.5)
        self.assertEqual(starts[2], 90.5)
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        for d in diffs:
            self.assertGreaterEqual(d, 45.0)

    def test_2_single_early_floor_wake_waits_again(self):
        """The floor sleep (0.4s to reach 90.5 from 90.1) wakes 0.05s
        early by simulated monotonic-clock resolution: the loop RE-READS
        the clock, sees 90.45 < 90.5, and waits again (a second 0.05s
        sleep) before starting exactly at the floor."""
        starts, sleeps = _drive_scheduler(
            [10.0, 0.0, 0.0, 0.0, 0.0],
            wake_delays=[0.5, 0.1, -0.05, 0.0, 0.1, 0.1], steps=30)
        self.assertEqual(sleeps[2:4], [0.4, 0.05])     # re-wait is visible
        self.assertEqual(starts[2], 90.5)              # never started at 90.45
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        for d in diffs:
            self.assertGreaterEqual(d, 45.0)

    def test_3_consecutive_early_wakes_never_start_before_floor(self):
        """Three consecutive early wakes (0.05s, 0.02s, 0.01s resolution)
        each trigger another re-read and re-wait: four floor sleeps total
        (0.4 + 0.05 + 0.02 + 0.01) and the refresh starts only when the
        actual clock reaches 90.5 — never before the floor."""
        starts, sleeps = _drive_scheduler(
            [10.0, 0.0, 0.0, 0.0, 0.0],
            wake_delays=[0.5, 0.1, -0.05, -0.02, -0.01, 0.0, 0.1, 0.1],
            steps=40)
        self.assertEqual(sleeps[2:6], [0.4, 0.05, 0.02, 0.01])
        self.assertEqual(starts[2], 90.5)
        self.assertTrue(all(s >= 90.5 for s in starts[2:]))
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        for d in diffs:
            self.assertGreaterEqual(d, 45.0)

    def test_4_wake_exactly_at_floor_proceeds(self):
        """A wake landing exactly ON the floor (90.5) proceeds with a
        single floor sleep and no re-wait."""
        starts, sleeps = _drive_scheduler(
            [10.0, 0.0, 0.0, 0.0, 0.0],
            wake_delays=[0.5, 0.1, 0.0, 0.1, 0.1], steps=30)
        self.assertEqual(sleeps[2], 0.4)               # the only floor sleep
        self.assertEqual(len([s for s in sleeps[2:4] if s < 44.0]), 1)
        self.assertEqual(starts[2], 90.5)              # exactly at the floor

    def test_5_wake_after_floor_proceeds_without_extra_waiting(self):
        """A wake landing AFTER the floor (90.7) proceeds immediately —
        no unnecessary additional sleep, spacing 45.2s ≥ cadence."""
        starts, sleeps = _drive_scheduler(
            [10.0, 0.0, 0.0, 0.0, 0.0],
            wake_delays=[0.5, 0.1, 0.2, 0.1, 0.1], steps=30)
        self.assertEqual(sleeps[2], 0.4)               # single floor sleep
        self.assertNotIn(0.0, [round(s, 6) for s in sleeps[2:4]])
        self.assertEqual(starts[2], 90.7)
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        self.assertGreaterEqual(diffs[2], 45.0)

    def test_6_overruns_still_skip_missed_slots(self):
        """No wake distortion: the 50s refresh still skips the missed 45s
        slot (next start 90s) and the 100s refresh still skips BOTH the
        45s and 90s slots (next start 135s) — no catch-up bursts."""
        starts50, sleeps50 = _drive_scheduler([50.0, 0.0, 0.0, 0.0], steps=30)
        self.assertEqual(starts50[1], 90.0)            # slot 45 skipped
        self.assertNotEqual(starts50[1], 50.0)
        self.assertEqual(sleeps50[0], 40.0)
        starts100, sleeps100 = _drive_scheduler([100.0, 0.0, 0.0, 0.0], steps=30)
        self.assertEqual(starts100[1], 135.0)          # slots 45 AND 90 skipped
        self.assertEqual(sleeps100[0], 35.0)

    def test_7_mixed_early_late_wakeups_never_shrink_spacing(self):
        """Fast, overrunning and instant cycles with alternating early and
        late wake-ups — every ACTUAL start-to-start interval stays at or
        above the configured cadence, including two floor holds."""
        starts, _ = _drive_scheduler(
            [10.0, 50.0, 0.0, 10.0, 0.0, 0.0],
            wake_delays=[0.5, -0.05, 0.1, -0.03, 0.2, 0.0, -0.04, 0.3, 0.1],
            steps=40)
        self.assertGreaterEqual(len(starts), 6)
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        for d in diffs:
            self.assertGreaterEqual(d, 45.0)
        self.assertEqual(diffs[0], 45.5)               # 0 → 45.5 (late wake)

    def test_8_refreshes_remain_sequential_no_overlap(self):
        """Across a mixed run: exactly one start per cycle, starts strictly
        increasing (each refresh completes before the next begins), and no
        back-to-back starts below the cadence."""
        starts, _ = _drive_scheduler(
            [10.0, 50.0, 0.0, 10.0, 0.0],
            wake_delays=[0.5, -0.05, 0.1, 0.0, -0.03, 0.2, 0.1], steps=40)
        self.assertGreaterEqual(len(starts), 5)
        self.assertTrue(all(b > a for a, b in zip(starts, starts[1:])))
        diffs = [round(b - a, 6) for a, b in zip(starts, starts[1:])]
        for d in diffs:
            self.assertGreaterEqual(d, 45.0)

    def test_9_horizon_unchanged_and_stale_stays_unresolved_on_refresh_failure(self):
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
            self.assertIsNone(tvl.token_price_evidence(WETH))   # stays unresolved
        o._cache[WETH] = (3000.0, now - 59.0,
                          {"binance": (3000.0, now - 59.0)})
        with patch("tvl._oracle", o), patch("tvl.time.time", return_value=now):
            ev = tvl.token_price_evidence(WETH)
        self.assertIsNotNone(ev)
        self.assertLess(ev["age_seconds"], 60.0)


if __name__ == "__main__":
    unittest.main()
