"""DSS-WO-ENG-018 — Canonical Execution Economics and Exact-Transaction Consistency.

The 13 required offline tests. Every test is deterministic: no live RPC, no
signing, no broadcasting, no deployment. Executor-level tests run with the
master switch armed inside the test environment and every downstream
boundary (sender, builder, signer, relay, audit sink, receipt) mocked —
nothing real is ever built, signed or submitted.

Coverage map (work-order numbering):
  T1  gas-price failure ≠ zero-cost economics            (WS-A.2 / WS-D)
  T2  unknown price/decimals ≠ native/18 assumptions     (WS-D)
  T3  gas cost & tx limit share the selected estimate + documented margin
                                                         (WS-A.3/4/5)
  T4  EIP-1559 expected expenditure vs max exposure      (WS-A.6)
  T5  WETH builder tip 10/20/30% in net profit; non-WETH no tip (WS-C)
  T6  Balancer fee exactly once; positive fee moves economics (WS-C)
  T7  pool flash-swap repayment exactly once             (WS-C)
  T8  lender-mode parity validation/adversarial/execution (WS-B)
  T9  mode/state change after validation → fail closed   (WS-B)
  T10 V2 fee mismatch ≠ execution-ready                  (WS-C)
  T11 detector probe not discarded by full-trade gas     (WS-A.1)
  T12 receipt-evidence result; pending relay ≠ executed  (WS-E)
  T13 gas-estimation call counts per mode; estimation vs simulation (WS-A)
"""
from __future__ import annotations

import os
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

W = 10 ** 18

WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
DAI = "0x6b175474e89094c44da98b954eedeac495271d0f"
TOKEN_A = "0x" + "aa" * 20
TOKEN_B = "0x" + "bb" * 20
POOL_1 = "0x" + "11" * 20
POOL_2 = "0x" + "22" * 20
POOL_3 = "0x" + "33" * 20
FAKE_ARB = "0x" + "99" * 20
FAKE_AGENT = "0x" + "44" * 20
TRIGGER_TX = "0x" + "ee" * 32


def _price_ev(price=3000.0):
    """R2 §R2-D price-evidence shape the enrich boundary consumes."""
    if price is None:
        return None
    return {"price_usd": price, "source": "binance",
            "timestamp": time.time(), "age_seconds": 0.0}

from config import CHAINS, NATIVE_PRICE_USD
from logger import Opportunity, OppType, ArbKind
from optimizer.execution_economics import ExecutionEconomics
from optimizer.opportunity_economics import EconomicsConfig, enrich
from executor.builder import (
    estimate_fee_envelope, builder_tip_bps_for, BUILDER_TIP_BPS_BY_COMPETITION,
    PRIORITY_FEE_FLOOR_WEI, BASE_FEE_MULTIPLIER,
)
from executor.lender import LenderChoice, verify_lender_mode
from validation.opportunity import OpportunityValidator
from validation.adversarial import AdversarialSimulator
from executor.executor import ArbExecutor
from executor.relay import RelayResult

SEPOLIA = 11155111
ETHEREUM = 1


def _base_opp(*, chain_id: int = ETHEREUM, is_mempool: bool = False,
              root_token: str = WETH, competition: str = "low") -> Opportunity:
    return Opportunity(
        opp_type=OppType.DEX_SPREAD,
        chain_id=chain_id,
        arb_kind=ArbKind.BACKRUN if is_mempool else ArbKind.CYCLE,
        block_number=100,
        tokens=[root_token, TOKEN_B, root_token],
        pools=[POOL_1, POOL_2],
        fees=[3000, 3000],
        dexes=["uniswap_v2", "uniswap_v2"],
        estimated_profit_usd=5.0,
        net_profit_usd=4.0,
        gas_cost_usd=0.5,
        competition_level=competition,
        simulation_profit_wei=0,
        metadata={},
    )


# ══════════════════════════════════════════════════════════════════════════════
# T1/T2 — enrich() fail-closed economics (WS-D)
# ══════════════════════════════════════════════════════════════════════════════

class TestGasPriceFailureNeverZeroCost(unittest.TestCase):
    """T1: a gas-price failure must never become zero-cost profitable
    economics — the canonical economics become UNRESOLVED (fail closed)."""

    def _opp(self, extra: dict) -> Opportunity:
        opp = _base_opp()
        opp.metadata = {
            "validated_profit_floor_wei": 2 * W,
            "validated_gas_units": 300_000,
            "root_token": WETH,
            **extra,
        }
        return opp

    def test_gas_price_unresolved_flag_marks_unresolved(self):
        opp = self._opp({"gas_price_unresolved": True})
        out = enrich(opp, native_price_usd=3000.0)
        self.assertEqual(out.metadata["economics_status"], "unresolved")
        self.assertIn("gas price", out.metadata["economics_unresolved_reason"])
        self.assertFalse(out.metadata["economics_profitable"])
        self.assertFalse(out.metadata["execution_ready"])
        self.assertNotIn("execution_economics", out.metadata)

    def test_zero_gas_price_is_not_a_cost_basis(self):
        # an explicitly present zero gas price is INVALID evidence, not free gas
        opp = self._opp({"gas_price_wei": 0})
        out = enrich(opp, native_price_usd=3000.0)
        self.assertEqual(out.metadata["economics_status"], "unresolved")

    def test_detector_estimator_failure_returns_none_tuple(self):
        """_estimate_gas_usd failure: tuple shape preserved (callers unpack),
        gas UNRESOLVED — never a zero-cost scalar."""
        from detectors.cycles import CycleDetector
        det = object.__new__(CycleDetector)
        det.w3 = MagicMock()
        det.w3.eth.gas_price = MagicMock(side_effect=RuntimeError("rpc down"))
        gas_usd, gas_wei = det._estimate_gas_usd(gas_units=100_000)
        self.assertIsNone(gas_usd)
        self.assertIsNone(gas_wei)


class TestUnknownTokenPriceAndDecimals(unittest.TestCase):
    """T2: unknown profit-token price/decimals cannot silently use the
    native-token price or an assumed 18 decimals — economics UNRESOLVED."""

    def _enrich(self, *, price, decimals, root=WETH):
        opp = _base_opp(root_token=root)
        opp.metadata = {
            "validated_profit_floor_wei": 2 * W,
            "validated_gas_units": 300_000,
            "gas_price_wei": 2_000_000_000,
            "root_token": root,
        }
        with patch("optimizer.opportunity_economics.token_price_evidence", return_value=_price_ev(price)), \
             patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=decimals):
            return enrich(opp, native_price_usd=3000.0)

    def test_unknown_price_is_unresolved_not_native(self):
        out = self._enrich(price=None, decimals=18)
        self.assertEqual(out.metadata["economics_status"], "unresolved")
        self.assertIn("not current market evidence", out.metadata["economics_unresolved_reason"])
        self.assertNotIn("execution_economics", out.metadata)

    def test_unknown_decimals_is_unresolved_not_18(self):
        out = self._enrich(price=3000.0, decimals=None)
        self.assertEqual(out.metadata["economics_status"], "unresolved")
        self.assertIn("decimals unknown", out.metadata["economics_unresolved_reason"])

    def test_resolved_price_and_decimals_produce_economics(self):
        out = self._enrich(price=3000.0, decimals=18)
        self.assertEqual(out.metadata["economics_status"], "resolved")
        self.assertIn("execution_economics", out.metadata)


# ══════════════════════════════════════════════════════════════════════════════
# T4 — EIP-1559 envelope (WS-A.6)
# ══════════════════════════════════════════════════════════════════════════════

class TestEip1559EnvelopeSeparation(unittest.TestCase):
    """T4: expected expenditure and maximum exposure are calculated
    separately — maxFeePerGas stays the ceiling, never the ordinary cost."""

    def _w3(self, *, base_fee=int(100e9), prio=int(2e9), fail_prio=False,
            fail_block=False):
        w3 = MagicMock()
        if fail_block:
            w3.eth.get_block.side_effect = RuntimeError("no block")
        else:
            w3.eth.get_block.return_value = {"baseFeePerGas": base_fee, "number": 100}
        if fail_prio:
            type(w3.eth).max_priority_fee = property(lambda _: (_ for _ in ()).throw(RuntimeError("no prio")))
        else:
            type(w3.eth).max_priority_fee = property(lambda _: prio)
        w3.eth.chain_id = ETHEREUM
        return w3

    def test_effective_and_max_fee_are_distinct(self):
        env = estimate_fee_envelope(self._w3())
        self.assertIsNotNone(env)
        self.assertEqual(env.effective_gas_price_wei, int(100e9) + int(2e9))
        self.assertEqual(env.max_fee_per_gas_wei,
                         int(int(100e9) * BASE_FEE_MULTIPLIER) + int(2e9))
        self.assertGreater(env.max_fee_per_gas_wei, env.effective_gas_price_wei)
        self.assertNotEqual(env.effective_gas_price_wei, env.max_fee_per_gas_wei)

    def test_total_fee_failure_is_none_not_zero(self):
        self.assertIsNone(estimate_fee_envelope(self._w3(fail_block=True)))

    def test_priority_failure_uses_documented_floor(self):
        env = estimate_fee_envelope(self._w3(fail_prio=True))
        self.assertIsNotNone(env)
        self.assertEqual(env.priority_fee_wei, int(PRIORITY_FEE_FLOOR_WEI))
        self.assertEqual(env.effective_gas_price_wei, int(100e9) + int(PRIORITY_FEE_FLOOR_WEI))

    def test_enrich_prices_gas_at_expected_effective_price(self):
        """Canonical economics stamp the EXPECTED effective price basis —
        the maxFee ceiling is never substituted as the ordinary cost."""
        env = estimate_fee_envelope(self._w3())
        opp = _base_opp()
        opp.metadata = {
            "validated_profit_floor_wei": 2 * W,
            "validated_gas_units": 1_000_000,
            "gas_price_wei": env.effective_gas_price_wei,
            "root_token": WETH,
        }
        with patch("optimizer.opportunity_economics.token_price_evidence", return_value=_price_ev(3000.0)), \
             patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=18):
            out = enrich(opp, native_price_usd=3000.0)
        econ = out.metadata["execution_economics"]
        self.assertEqual(econ["gas_price_basis"], "expected_effective_eip1559")
        self.assertEqual(econ["gas_price_wei"], env.effective_gas_price_wei)
        self.assertEqual(econ["gas_price_wei"], env.effective_gas_price_wei)
        self.assertNotEqual(econ["gas_price_wei"], env.max_fee_per_gas_wei)
        self.assertEqual(econ["gas_cost_native_wei"], 1_000_000 * env.effective_gas_price_wei)


# ══════════════════════════════════════════════════════════════════════════════
# T5/T6/T7 — cost components exactly once, correct denomination (WS-C)
# ══════════════════════════════════════════════════════════════════════════════

def _economics_opp(*, root=WETH, competition="low", mode=1, extra=None):
    opp = _base_opp(root_token=root, competition=competition)
    opp.metadata = {
        "validated_profit_floor_wei": 10 * W,      # gross, token base units
        "validated_gas_units": 500_000,
        "gas_price_wei": 2_000_000_000,            # 2 gwei expected effective
        "root_token": root,
        "validated_lender_mode": mode,
        "quote_amount_in_raw": 2_000_000,
        **(extra or {}),
    }
    return opp


def _run_enrich(opp, **kw):
    _price = kw.pop("price", None)
    with patch("optimizer.opportunity_economics.token_price_evidence",
               return_value=_price_ev(3000.0 if _price is None else _price)), \
         patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=18):
        return enrich(opp, native_price_usd=3000.0, **kw)


class TestBuilderTipEconomics(unittest.TestCase):
    """T5: the WETH builder tip (10/20/30%) is inside deterministic net
    profit; non-WETH paths incur no tip the contract does not pay."""

    GROSS = 10 * W
    GAS_TOKEN = None  # computed: 500k × 2 gwei = 1e12 native wei → 1e12 × 3000 / 1e18 × 1e18

    def _econ(self, opp):
        out = _run_enrich(opp)
        return out, out.metadata["execution_economics"]

    def test_weth_tip_10_20_30_percent_included(self):
        expected_bps = (BUILDER_TIP_BPS_BY_COMPETITION["low"],
                        BUILDER_TIP_BPS_BY_COMPETITION["medium"],
                        BUILDER_TIP_BPS_BY_COMPETITION["high"])
        self.assertEqual(expected_bps, (1000, 2000, 3000))
        nets = []
        for level in ("low", "medium", "high"):
            out, econ = self._econ(_economics_opp(competition=level))
            self.assertTrue(econ["builder_tip_paid_path"])
            self.assertEqual(econ["builder_tip_bps"], expected_bps[("low", "medium", "high").index(level)])
            self.assertEqual(econ["builder_tip_token"], self.GROSS * expected_bps[("low", "medium", "high").index(level)] // 10_000)
            nets.append(econ["deterministic_net_token"])
        # strictly decreasing as the tip percentage grows — the tip is IN the net
        self.assertEqual(nets[0], nets[1] + (self.GROSS * 1000 // 10_000))
        self.assertEqual(nets[1], nets[2] + (self.GROSS * 1000 // 10_000))

    def test_non_weth_path_pays_no_tip(self):
        opp = _economics_opp(root=USDC, competition="high")
        out, econ = self._run(opp)
        self.assertFalse(econ["builder_tip_paid_path"])
        self.assertEqual(econ["builder_tip_token"], 0)
        self.assertEqual(econ["builder_tip_bps"], 0)

    def _run(self, opp):
        out = _run_enrich(opp)
        return out, out.metadata["execution_economics"]

    def test_net_formula_accounts_tip_exactly_once(self):
        out, econ = self._run(_economics_opp(competition="medium"))
        gross = econ["gross_profit_token"]
        gas = econ["gas_cost_token"]
        tip = econ["builder_tip_token"]
        buffer = econ["execution_buffer_token"]
        self.assertEqual(econ["deterministic_net_token"],
                         gross - gas - tip - buffer)
        # and the canonical dataclass agrees (one arithmetic, one source)
        e = ExecutionEconomics(gross_profit_wei=gross, gas_cost_wei=gas,
                               builder_tip_wei=tip, execution_buffer_wei=buffer)
        self.assertEqual(e.deterministic_net_wei, econ["deterministic_net_token"])


class TestBalancerFeeExactlyOnce(unittest.TestCase):
    """T6: the Balancer flash-loan fee is included EXACTLY once for mode-0
    candidates (Exec.sol repays amounts[0] + feeAmounts[0] while the mode-0
    yieldOut quote does not deduct it); a positive fee moves the result."""

    AMOUNT_IN = 2_000_000

    def _mode0(self, extra):
        return _economics_opp(mode=0, extra={"quote_amount_in_raw": self.AMOUNT_IN, **(extra or {})})

    def test_fee_included_exactly_once(self):
        out, econ = self._run(self._mode0({"balancer_flash_loan_fee_wad": 5_000_000_000_000_000}))
        self.assertEqual(econ["flashloan_fee_source"], "protocol_fees_collector_wad_evidence")
        self.assertEqual(econ["flashloan_fee_token"], int(self.AMOUNT_IN * 0.005))
        gross, gas, tip, buffer = (econ["gross_profit_token"], econ["gas_cost_token"],
                                   econ["builder_tip_token"], econ["execution_buffer_token"])
        self.assertEqual(econ["deterministic_net_token"],
                         gross - gas - tip - buffer - int(self.AMOUNT_IN * 0.005))

    def test_positive_fee_changes_the_economics_result(self):
        _, zero = self._run(self._mode0({"balancer_flash_loan_fee_wad": 0}))
        _, with_fee = self._run(self._mode0({"balancer_flash_loan_fee_wad": 5_000_000_000_000_000}))
        self.assertEqual(zero["flashloan_fee_token"], 0)
        self.assertGreater(zero["deterministic_net_token"], with_fee["deterministic_net_token"])
        self.assertEqual(zero["deterministic_net_token"] - with_fee["deterministic_net_token"],
                         int(self.AMOUNT_IN * 0.005))

    def test_unresolved_fee_never_assumed_zero(self):
        opp = self._mode0({"balancer_flash_loan_fee_unresolved": True})
        out = _run_enrich(opp)
        self.assertEqual(out.metadata["economics_status"], "unresolved")
        self.assertIn("Balancer flash-loan fee unresolved",
                      out.metadata["economics_unresolved_reason"])
        self.assertFalse(out.metadata["execution_ready"])
        self.assertNotIn("execution_economics", out.metadata)

    def test_mode1_carries_no_balancer_fee(self):
        out, econ = self._run(_economics_opp(mode=1))
        self.assertEqual(econ["flashloan_fee_token"], 0)
        self.assertEqual(econ["flashloan_fee_source"], "none_mode1_no_external_lender")

    def _run(self, opp):
        out = _run_enrich(opp)
        return out, out.metadata["execution_economics"]


class TestFlashSwapRepaymentExactlyOnce(unittest.TestCase):
    """T7: mode-1's first-pool repayment is ALREADY modelled inside the
    mode-1 yieldOut debt — canonical economics must not deduct it again."""

    def test_no_second_deduction_of_pool_repayment(self):
        out, econ = self._run(_economics_opp(mode=1))
        self.assertEqual(econ["flashloan_fee_token"], 0)
        gross, gas, tip, buffer = (econ["gross_profit_token"], econ["gas_cost_token"],
                                   econ["builder_tip_token"], econ["execution_buffer_token"])
        self.assertEqual(econ["deterministic_net_token"], gross - gas - tip - buffer)

    def test_explicit_fee_evidence_is_honoured_not_doubled(self):
        # an explicitly provided fee figure wins (no second Vault-derived add)
        out, econ = self._run(_economics_opp(mode=1, extra={"flashloan_fee_token": 7}))
        self.assertEqual(econ["flashloan_fee_token"], 7)
        self.assertEqual(econ["flashloan_fee_source"], "explicit_metadata")

    def test_amm_fees_not_double_subtracted(self):
        """gross is the CONTRACT quote (pool fees already netted inside it);
        the enrichment subtracts only gas/tip/loan-fee/buffer — never AMM
        fees again."""
        out, econ = self._run(_economics_opp(mode=1))
        gross = econ["gross_profit_token"]
        subtractions = (econ["gas_cost_token"] + econ["flashloan_fee_token"]
                        + econ["protocol_cost_token"] + econ["builder_tip_token"]
                        + econ["execution_buffer_token"])
        self.assertEqual(econ["deterministic_net_token"], gross - subtractions)

    def _run(self, opp):
        out = _run_enrich(opp)
        return out, out.metadata["execution_economics"]


# ══════════════════════════════════════════════════════════════════════════════
# T3 — gas evidence & margin (WS-A.3/4/5) — executor-level, fully mocked
# ══════════════════════════════════════════════════════════════════════════════

class _ExecutorHarness:
    """Armed executor with every downstream boundary mocked (ENG-016 style).
    Nothing is ever really built, signed or submitted."""

    def arm(self):
        self._original = CHAINS[SEPOLIA].arb_exec_address
        CHAINS[SEPOLIA].arb_exec_address = FAKE_ARB
        self._env = patch.dict(os.environ, {"EXECUTE_ONCHAIN": "true"})
        self._env.start()
        self.audit_patch = patch("executor.executor.execution_audit.record_execution", MagicMock())
        self.audit_patch.start()
        self.get_sender = patch("executor.executor.get_sender", return_value=FAKE_AGENT).start()
        self.build_tx = patch("executor.executor.build_execute_tx",
                              return_value={"to": FAKE_ARB, "value": 0}).start()
        self.sign = patch("executor.executor.sign_transaction",
                          return_value=b"\x01\x02\x03").start()
        self.relay = patch("executor.executor.relay_transaction",
                           return_value=RelayResult(success=True, tx_hash="0xabc",
                                                    method="flashbots")).start()
        self.executor = ArbExecutor(MagicMock(), chain_id=SEPOLIA)
        # R3 harness evidence (R3-B/R3-E): a resolvable head inside the
        # validated window, and the pre-sign requote the executor performs.
        self.executor.w3.eth.block_number = 100
        self.executor._arb_exec.functions.yieldOut.return_value.call.return_value = (
            (2_500_000, 10**24, [], [], [], "", 1), 10**24)
        # R4 harness evidence: canonical validation-block read (R4-C), live
        # Balancer collector WAD read (R4-B), current pre-sign price
        # observations within the freshness horizon (R4-A).
        self.executor.w3.eth.get_block.return_value = {
            "number": 100, "hash": "0x" + "ab" * 32}
        patch("executor.executor.balancer_flash_loan_fee_wad",
              return_value=5_000_000_000_000_000).start()
        from config import get_chain as _gc
        _native_addr = _gc(SEPOLIA).wrapped_native
        def _fresh_ev(addr, _pp=1000.0):
            is_native = str(addr).lower() == str(_native_addr).lower()
            p = 3000.0 if is_native else _pp
            return {"price_usd": p, "source": "binance",
                    "timestamp": time.time(), "age_seconds": 1.0, "sources": []}
        patch("executor.executor.token_price_evidence",
              side_effect=_fresh_ev).start()
        self.executor.use_flashbots = False

    def disarm(self):
        self._env.stop()
        CHAINS[SEPOLIA].arb_exec_address = self._original


class TestGasEvidenceAndMargin(unittest.TestCase, _ExecutorHarness):
    """T3: the transaction gas limit and the canonical gas cost use the SAME
    selected execution estimate; the limit adds the documented margin only."""

    def setUp(self):
        self.arm()
        self.addCleanup(self.disarm)

    def _mempool_opp(self, validated_units=100_000):
        opp = _base_opp(chain_id=SEPOLIA, is_mempool=True, root_token=TOKEN_A)
        opp.metadata = {
            "trigger_tx": "",
            "is_mempool": True,
            "execution_simulated": True,
            "execution_ready": True,
            "execution_supported": True,
            "validated_profit_floor_wei": 3 * W,
            "validated_gas_units": validated_units,
            "validated_lender_mode": 1,
            "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1,
            "quote_returned": True,
            "validation_block": 100,
            "validation_block_hash": "0x" + "ab" * 32,
            "validated_lender": "pool_flash_swap",
            "gas_price_wei": 2_000_000_000,
            "gas_fee_envelope": {"base_fee_wei": 100_000_000_000, "priority_fee_wei": 2_000_000_000, "effective_gas_price_wei": 102000000000, "max_fee_per_gas_wei": 122_000_000_000},
                        # R1-D/§R1-F: canonical economics evidence + the approved fee envelope the
                        # final pre-sign re-check consumes.
                        "execution_economics": {"gross_profit_token": 3000000000000000000, "gas_cost_token": 0, "flashloan_fee_token": 0, "protocol_cost_token": 0, "builder_tip_token": 0, "builder_tip_bps": 0, "builder_tip_paid_path": False, "execution_buffer_token": 0, "deterministic_net_token": 3000000000000000000, "gas_units": 100000, "gas_units_source": "validated", "gas_price_wei": 102000000000, "gas_price_basis": "expected_effective_eip1559", "gas_cost_native_wei": 0, "fee_model": "eip1559", "l1_data_fee_wei": 0, "l1_data_fee_source": "none_no_separate_l1_component", "native_price_usd": 3000.0, "native_price_source": "oracle", "profit_token_decimals": 18, "profit_token_price_usd": 1000.0, "net_profit_usd": 0.0},
            "economics_profitable": True,
            "root_token": TOKEN_A,
        }
        return opp

    def test_limit_margined_from_the_same_evidence(self):
        result = self.executor.submit(self._mempool_opp(validated_units=100_000))
        self.assertEqual(result.outcome, "submitted")  # WS-E: flashbots acceptance ≠ executed
        # LIMIT: the validated estimate × documented GAS_MULTIPLIER margin
        self.assertEqual(self.build_tx.call_args.kwargs["gas_units"], 120_000)
        # and the estimate is NOT the stale detector heuristic
        self.assertNotEqual(self.build_tx.call_args.kwargs["gas_units"], 350_000)

    def test_missing_execution_grade_gas_fails_closed(self):
        opp = self._mempool_opp()
        del opp.metadata["validated_gas_units"]
        opp.metadata["gas_units"] = 350_000   # stale detector heuristic present
        self.assertIsNone(self.executor.submit(opp))
        self.build_tx.assert_not_called()

    def test_no_detector_heuristic_gas_limit(self):
        """A candidate with ONLY the detector heuristic (never validated)
        cannot reach the builder: gas evidence must be execution-grade."""
        opp = self._mempool_opp()
        del opp.metadata["validated_gas_units"]
        self.assertIsNone(self.executor.submit(opp))
        self.build_tx.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# T8/T9 — lender-mode parity & fail-closed state change (WS-B)
# ══════════════════════════════════════════════════════════════════════════════

def _validator_fixture(*, profit=750_000, amount_in=2_500_000, quote_raises=None):
    """Deterministic OpportunityValidator with a counting fake contract."""
    captured = {"yieldOut_calls": [], "estimate_gas_calls": 0, "eth_call_calls": 0}
    ad_tokens = [WETH, TOKEN_A, WETH]
    ad_pools = [POOL_1, POOL_2]
    ad_fees = [3000, 3000]

    quote_failures_left = {"n": 1 if quote_raises is not None else 0}

    class FakeFunctions:
        def yieldOut(self, raw):
            class Pending:
                def call(self, *, block_identifier=None):
                    captured["yieldOut_calls"].append(raw)
                    if quote_failures_left["n"] > 0:
                        quote_failures_left["n"] -= 1
                        raise quote_raises
                    return ((amount_in, 0, ad_tokens, ad_pools,
                             ad_fees, ad_tokens[0], raw[6]), profit)
            return Pending()

        def swap(self, ad, force_balancer, tip, valid_until):
            captured.setdefault("swap_calls", []).append(
                (ad, force_balancer, tip, valid_until))
            class Pending:
                def build_transaction(self, kwargs):
                    return {"from": kwargs.get("from")}
            return Pending()

    class FakeContract:
        functions = FakeFunctions()
        address = FAKE_ARB

    class FakeEth:
        block_number = 100

        def get_block(self, which):
            return {"number": 100, "hash": "0x" + "bb" * 32}

        def estimate_gas(self, tx, block_identifier=None):
            captured["estimate_gas_calls"] += 1
            return 123_456

        def call(self, tx, block_identifier=None):
            captured["eth_call_calls"] += 1
            return b""

    class FakeW3:
        eth = FakeEth()

        def to_checksum_address(self, v):
            return v

    validator = OpportunityValidator.__new__(OpportunityValidator)
    validator.w3 = FakeW3()
    validator.chain_id = ETHEREUM
    validator.address = FAKE_ARB
    validator.contract = FakeContract()
    return validator, captured


def _validation_opp(*, is_mempool: bool) -> Opportunity:
    opp = _base_opp(is_mempool=is_mempool)
    opp.metadata = {
        "execution_supported": True,
        "fees_pip": [3000, 3000], "validation_block": 100, "validation_block_hash": "0x" + "ab" * 32, "quote_returned": True,
        "protocols": ["uniswap_v3", "uniswap_v3"],
        "is_mempool": is_mempool,
        "arb_kind": ArbKind.BACKRUN.value if is_mempool else ArbKind.CYCLE.value,
    }
    return opp


class TestLenderModeParity(unittest.TestCase):
    """T8: validation, adversarial simulation and execution agree on the
    lender mode — for ordinary AND mempool opportunities."""

    def _validate(self, opp, *, select_mode=0, balancer_available=True):
        validator, captured = _validator_fixture()
        with patch("validation.opportunity.select_lender",
                   return_value=LenderChoice(force_balancer=(select_mode == 0),
                                             mode=select_mode,
                                             lender_name="balancer" if select_mode == 0 else "pool_flash_swap")), \
             patch("validation.opportunity.recorded_agent_address",
                   return_value=FAKE_AGENT):
            result = validator.validate(opp, block_number=100)
        return result, captured

    def test_mempool_validates_only_mode1(self):
        """The mempool path deliberately executes mode 1 (pool flash swap);
        validation must NOT waste an attempt on Balancer mode 0 — the mode
        the executor would never use."""
        result, captured = self._validate(_validation_opp(is_mempool=True))
        self.assertTrue(result.ok)
        self.assertEqual(result.lender_mode, 1)
        self.assertEqual([e["mode"] for e in result.mode_attempts], [1])
        # and the quote itself ran with mode 1
        self.assertEqual(captured["yieldOut_calls"][0][6], 1)

    def test_ordinary_prefers_balancer_when_liquid(self):
        result, captured = self._validate(_validation_opp(is_mempool=False), select_mode=0)
        self.assertTrue(result.ok)
        self.assertEqual(result.lender_mode, 0)
        self.assertEqual(captured["yieldOut_calls"][0][6], 0)

    def test_ordinary_flashswap_preferred_when_balancer_short(self):
        result, captured = self._validate(_validation_opp(is_mempool=False), select_mode=1)
        self.assertTrue(result.ok)
        self.assertEqual(result.lender_mode, 1)
        self.assertEqual(captured["yieldOut_calls"][0][6], 1)

    def test_executor_carries_the_validated_mode(self):
        """Execution constructs the SAME mode validation confirmed — no
        re-selection at execution time."""
        harness = _ExecutorHarness(); harness.arm(); self.addCleanup(harness.disarm)
        opp = _base_opp(chain_id=SEPOLIA, is_mempool=True, root_token=TOKEN_A)
        opp.metadata = {
            "is_mempool": True,
            "execution_simulated": True, "execution_ready": True,
            "execution_supported": True,
            "validated_profit_floor_wei": 3 * W,
            "validated_gas_units": 100_000,
            "validated_lender_mode": 1,
            "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1,
            "quote_returned": True,
            "fees_pip": [3000, 3000], "validation_block": 100, "validation_block_hash": "0x" + "ab" * 32, "quote_returned": True,
            "gas_price_wei": 2_000_000_000,
            "gas_fee_envelope": {"base_fee_wei": 100000000000, "priority_fee_wei": 2000000000, "effective_gas_price_wei": 102000000000, "max_fee_per_gas_wei": 122000000000}, "execution_economics": {"gross_profit_token": 3000000000000000000, "gas_cost_token": 0, "flashloan_fee_token": 0, "protocol_cost_token": 0, "builder_tip_token": 0, "builder_tip_bps": 0, "builder_tip_paid_path": False, "execution_buffer_token": 0, "deterministic_net_token": 3000000000000000000, "gas_units": 100000, "gas_units_source": "validated", "gas_price_wei": 102000000000, "gas_price_basis": "expected_effective_eip1559", "gas_cost_native_wei": 0, "fee_model": "eip1559", "l1_data_fee_wei": 0, "l1_data_fee_source": "none_no_separate_l1_component", "native_price_usd": 3000.0, "native_price_source": "oracle", "profit_token_decimals": 18, "profit_token_price_usd": 1000.0, "net_profit_usd": 0.0},
            "economics_profitable": True,
            "root_token": TOKEN_A,
        }
        harness.executor.submit(opp)
        arb_data = harness.build_tx.call_args.kwargs["arb_data"]
        self.assertEqual(arb_data["mode"], 1)
        self.assertEqual(harness.build_tx.call_args.kwargs["force_balancer"], False)

    def test_executor_carries_balancer_mode_for_ordinary(self):
        harness = _ExecutorHarness(); harness.arm(); self.addCleanup(harness.disarm)
        opp = _base_opp(chain_id=SEPOLIA, root_token=TOKEN_A)
        opp.metadata = {
            "execution_simulated": True, "execution_ready": True,
            "execution_supported": True,
            "arb_data": None,
            "validated_profit_floor_wei": 3 * W,
            "validated_gas_units": 100_000,
            "validated_lender_mode": 0,
            "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 0,
            "quote_returned": True,
            "validation_block": 100,
            "validation_block_hash": "0x" + "ab" * 32,
            "balancer_flash_loan_fee_wad": 5_000_000_000_000_000,
            "gas_price_wei": 2_000_000_000,
            "gas_fee_envelope": {"base_fee_wei": 100_000_000_000, "priority_fee_wei": 2_000_000_000, "effective_gas_price_wei": 102000000000, "max_fee_per_gas_wei": 122_000_000_000},
                        # R1-D/§R1-F: canonical economics evidence + the approved fee envelope the
                        # final pre-sign re-check consumes.
                        "execution_economics": {"gross_profit_token": 3000000000000000000, "gas_cost_token": 0, "flashloan_fee_token": 0, "protocol_cost_token": 0, "builder_tip_token": 0, "builder_tip_bps": 0, "builder_tip_paid_path": False, "execution_buffer_token": 0, "deterministic_net_token": 3000000000000000000, "gas_units": 100000, "gas_units_source": "validated", "gas_price_wei": 102000000000, "gas_price_basis": "expected_effective_eip1559", "gas_cost_native_wei": 0, "fee_model": "eip1559", "l1_data_fee_wei": 0, "l1_data_fee_source": "none_no_separate_l1_component", "native_price_usd": 3000.0, "native_price_source": "oracle", "profit_token_decimals": 18, "profit_token_price_usd": 1000.0, "net_profit_usd": 0.0},
            "economics_profitable": True,
            "root_token": TOKEN_A,
            "optimal_amount_in": 1_000_000,
            "quote_amount_in_raw": 2_500_000,
            "quote_amount_in_mode": 0,
        }
        with patch("executor.executor.verify_lender_mode", return_value=True), \
             patch("executor.executor.get_optimal_amount",
                   return_value=SimpleNamespace(amount_in=1_000_000, expected_profit=3 * W)):
            harness.executor.submit(opp)
        arb_data = harness.build_tx.call_args.kwargs["arb_data"]
        self.assertEqual(arb_data["mode"], 0)
        self.assertEqual(harness.build_tx.call_args.kwargs["force_balancer"], True)

    def test_adversarial_models_the_validated_mode(self):
        """The backrun's adversarial simulation uses the ACTUAL candidate
        mode and the SAME policy tip — never a hardcoded Balancer mode 0
        with a zero tip — and does not re-run the (pure, same-block)
        yieldOut quote."""
        sim = AdversarialSimulator.__new__(AdversarialSimulator)
        sim.w3 = MagicMock()
        sim.w3.to_checksum_address = lambda v: v
        sim.chain_id = ETHEREUM
        sim.address = FAKE_ARB
        contract = MagicMock()
        contract.functions.swap.return_value.build_transaction.return_value = {}
        contract.functions.yieldOut = MagicMock(
            side_effect=AssertionError("yieldOut must NOT be re-run — validated evidence is reused"))
        sim.contract = contract
        opp = _base_opp(competition="medium")
        opp.metadata = {
            "validated_lender_mode": 0,
            "quote_amount_in_raw": 2_500_000,
            "validated_profit_floor_wei": 700_000,
            "fees_pip": [3000, 3000], "validation_block": 100, "validation_block_hash": "0x" + "ab" * 32, "quote_returned": True,
        }
        tx = sim._build_candidate_tx(opp, FAKE_AGENT, 100)
        args = contract.functions.swap.call_args.args
        raw, force_balancer, tip, valid_until = args
        self.assertEqual(raw[6], 0)                 # validated Balancer mode
        self.assertTrue(force_balancer)
        self.assertEqual(raw[0], 0)                 # R1-C: amountIn = 0 — the SAME
        # contract-computed optimal-borrow policy the final mempool tx uses
        self.assertEqual(raw[1], 700_000)           # validated retention floor
        self.assertEqual(tip, builder_tip_bps_for("medium"))   # SAME policy tip
        contract.functions.yieldOut.assert_not_called()

        # and for a flash-swap-validated candidate the mode carries through
        contract2 = MagicMock()
        contract2.functions.swap.return_value.build_transaction.return_value = {}
        sim.contract = contract2
        opp.metadata["validated_lender_mode"] = 1
        sim._build_candidate_tx(opp, FAKE_AGENT, 100)
        raw2, force2, tip2, _ = contract2.functions.swap.call_args.args
        self.assertEqual(raw2[6], 1)
        self.assertFalse(force2)


class TestModeStateChangeFailClosed(unittest.TestCase):
    """T9: an execution-relevant state change after validation (mode-0
    liquidity gone) fails CLOSED — never a silent substitution of the other,
    unvalidated lender mode."""

    def test_balancer_liquidity_short_fails_closed(self):
        harness = _ExecutorHarness(); harness.arm(); self.addCleanup(harness.disarm)
        opp = _base_opp(chain_id=SEPOLIA, root_token=TOKEN_A)
        opp.metadata = {
            "execution_simulated": True, "execution_ready": True,
            "execution_supported": True,
            "arb_data": None,
            "validated_profit_floor_wei": 3 * W,
            "validated_gas_units": 100_000,
            "validated_lender_mode": 0,
            "gas_price_wei": 2_000_000_000,
            "gas_fee_envelope": {"base_fee_wei": 100_000_000_000, "priority_fee_wei": 2_000_000_000, "effective_gas_price_wei": 102000000000, "max_fee_per_gas_wei": 122_000_000_000},
                        # R1-D/§R1-F: canonical economics evidence + the approved fee envelope the
                        # final pre-sign re-check consumes.
                        "execution_economics": {"gross_profit_token": 3000000000000000000, "gas_cost_token": 0, "flashloan_fee_token": 0, "protocol_cost_token": 0, "builder_tip_token": 0, "builder_tip_bps": 0, "builder_tip_paid_path": False, "execution_buffer_token": 0, "deterministic_net_token": 3000000000000000000, "gas_units": 100000, "gas_units_source": "validated", "gas_price_wei": 102000000000, "gas_price_basis": "expected_effective_eip1559", "gas_cost_native_wei": 0, "fee_model": "eip1559", "l1_data_fee_wei": 0, "l1_data_fee_source": "none_no_separate_l1_component", "native_price_usd": 3000.0, "native_price_source": "oracle", "profit_token_decimals": 18, "profit_token_price_usd": 1000.0, "net_profit_usd": 0.0},
            "economics_profitable": True,
            "root_token": TOKEN_A,
            "optimal_amount_in": 1_000_000,
            "quote_amount_in_raw": 2_500_000,
            "quote_amount_in_mode": 0,
        }
        with patch("executor.lender._get_token_balance", return_value=999_999), \
             patch("executor.executor.get_optimal_amount",
                   return_value=SimpleNamespace(amount_in=1_000_000, expected_profit=3 * W)):
            result = harness.executor.submit(opp)
        self.assertIsNone(result)                       # fail closed
        harness.build_tx.assert_not_called()            # no transaction
        harness.sign.assert_not_called()
        # and specifically: no silent mode-1 substitution was ever attempted

    def test_verify_lender_mode_accepts_flashswap_unconditionally(self):
        self.assertTrue(verify_lender_mode(MagicMock(), ETHEREUM, WETH, 0, 1))
        self.assertFalse(verify_lender_mode(MagicMock(), ETHEREUM, WETH, 0, 7))


# ══════════════════════════════════════════════════════════════════════════════
# T10 — V2 fee mismatch (WS-C audit)
# ══════════════════════════════════════════════════════════════════════════════

class TestV2FeeMismatchNotExecutionReady(unittest.TestCase):
    """T10: the pinned contract's V2 math is the FIXED 997/1000 formula —
    a V2 pool whose actual fee differs must not be marked execution-ready."""

    def _opp_with(self, versions, fees_bps):
        opp = _validation_opp(is_mempool=False)
        opp.metadata["versions"] = versions
        opp.metadata["fees_bps"] = fees_bps
        # the pip array is the normalization's FIRST source — override it too
        opp.metadata["fees_pip"] = [f * 100 for f in fees_bps]
        return opp

    def test_mismatched_v2_fee_rejected_before_any_quote(self):
        validator, captured = _validator_fixture()
        opp = self._opp_with(["v2", "v2"], [25, 25])   # e.g. PancakeV2-style 0.25%
        with patch("validation.opportunity.recorded_agent_address", return_value=FAKE_AGENT):
            result = validator.validate(opp, block_number=100)
        self.assertFalse(result.ok)
        self.assertIn("v2 fee mismatch", result.reason)
        self.assertFalse(result.quote_attempted)        # no quote was attempted
        self.assertEqual(captured["yieldOut_calls"], [])

    def test_consistent_v2_fee_reaches_the_quote(self):
        validator, captured = _validator_fixture()
        opp = self._opp_with(["v2", "v2"], [30, 30])
        with patch("validation.opportunity.select_lender",
                   return_value=LenderChoice(True, 0, "balancer")), \
             patch("validation.opportunity.recorded_agent_address", return_value=FAKE_AGENT):
            result = validator.validate(opp, block_number=100)
        self.assertTrue(result.quote_attempted)
        self.assertEqual(captured["yieldOut_calls"][0][6], 0)


# ══════════════════════════════════════════════════════════════════════════════
# T11 — detector probe vs full-trade gas (WS-A.1)
# ══════════════════════════════════════════════════════════════════════════════

class TestDetectorProbeNotDiscardedByFullGas(unittest.TestCase):
    """T11: early detector screening must not discard an otherwise viable
    candidate solely because a NOMINAL probe was charged a FULL final-trade
    gas estimate (the old net_profit_usd < MIN_PROFIT_USD discard)."""

    def test_probe_survives_a_full_trade_gas_estimate(self):
        from graph import TokenGraph, PoolEdge
        from detectors.cycles import CycleDetector

        reserves = {
            POOL_1: (WETH, USDC, 100 * W, 200_000 * W),
            POOL_2: (USDC, DAI, 150_000 * W, 150_000 * W),
            POOL_3: (DAI, WETH, 1_900_000 * W, 1_000 * W),
        }
        g = TokenGraph(w3=None, chain_id=1)
        edges = []
        for pool_addr, (t0, t1, r0, r1) in reserves.items():
            edges.append(PoolEdge(pool_addr, "UniswapV2", t0, t1, r0, r1, 30, 2,
                                  tvl_usd=1_000_000, protocol="uniswap_v2",
                                  pool_token0=t0, pool_token1=t1))
            edges.append(PoolEdge(pool_addr, "UniswapV2", t1, t0, r1, r0, 30, 2,
                                  tvl_usd=1_000_000, protocol="uniswap_v2",
                                  pool_token0=t0, pool_token1=t1))
        g.upsert_pool_edges(edges)
        cycles = g.find_cycles(source_tokens=[WETH], max_hops=3, min_profit_ratio=0.0001)
        self.assertTrue(cycles)

        w3 = MagicMock()
        w3.eth.chain_id = 1
        detector = CycleDetector(w3, g, MagicMock(), None, chain_id=1)
        # A deliberately LARGE full-trade-scale gas estimate against the
        # nominal-probe profit: the OLD net gate (probe profit − full-trade
        # gas < MIN_PROFIT_USD → discard) would have dropped the candidate.
        gas_usd = 50.0            # ~$50 gas vs a ~$0.40 $10-probe profit
        gas_wei = int(50.0 / 3000.0 * W)
        with patch("detectors.cycles.token_price", side_effect=lambda a: 3000.0 if a.lower() == WETH.lower() else None), \
             patch("tvl.token_price", side_effect=lambda a: 3000.0 if a.lower() == WETH.lower() else None):
            opps = detector.simulate_and_build(cycles, block_number=100,
                                               gas_usd=gas_usd, gas_wei=gas_wei)
        self.assertGreaterEqual(len(opps), 1)
        opp = opps[0]
        # the detector gas evidence is carried honestly (resolved here)
        self.assertTrue(opp.metadata["detector_gas_estimated"])
        # the informational net figure may be negative — but the candidate
        # was NOT discarded on it (gross/viability screening preserved)
        self.assertGreater(opp.metadata["quote_profit_wei"], 0)


# ══════════════════════════════════════════════════════════════════════════════
# T12 — receipt evidence & outcome taxonomy (WS-E)
# ══════════════════════════════════════════════════════════════════════════════

class TestConfirmedExecutionEvidence(unittest.TestCase, _ExecutorHarness):
    """T12: the final result uses receipt evidence (actual gas used ×
    effective gas price, DONE gross, WETH tip); a pending relay submission
    is never reported as executed."""

    def setUp(self):
        self.arm()

    def _direct(self, receipt):
        # every override is its own cleanup-scoped patcher — a stale relay
        # patch must never leak into sibling tests
        direct_relay = patch("executor.executor.relay_transaction",
                             return_value=RelayResult(success=True, tx_hash="0xdead", method="direct"))
        direct_relay.start()
        self.addCleanup(direct_relay.stop)
        receipt_patcher = patch("executor.executor.wait_for_receipt", return_value=receipt)
        receipt_patcher.start()
        self.addCleanup(receipt_patcher.stop)

    def _done_receipt(self, *, status=1, gas_used=300_000, eff_price=2_000_000_000,
                      token=None, amt=2 * W):
        from config import get_chain
        token = token or get_chain(SEPOLIA).wrapped_native   # the chain's WETH
        receipt = {"status": status, "gasUsed": gas_used,
                   "effectiveGasPrice": eff_price, "logs": []}
        done = [SimpleNamespace(args=SimpleNamespace(token=token, amt=amt))]
        processor = MagicMock(return_value=done)
        self.executor._arb_exec.events.DONE.return_value.process_receipt = processor
        return receipt

    def test_direct_confirmation_uses_receipt_evidence(self):
        self._direct(self._done_receipt())
        opp = _base_opp(chain_id=SEPOLIA, is_mempool=True, root_token=TOKEN_A, competition="low")
        opp.metadata = {
            "is_mempool": True,
            "execution_simulated": True, "execution_ready": True,
            "execution_supported": True,
            "validated_profit_floor_wei": 3 * W,
            "validated_gas_units": 100_000,
            "validated_lender_mode": 1,
            "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1,
            "quote_returned": True,
            "fees_pip": [3000, 3000], "validation_block": 100, "validation_block_hash": "0x" + "ab" * 32, "quote_returned": True,
            "gas_price_wei": 2_000_000_000,
            "gas_fee_envelope": {"base_fee_wei": 100000000000, "priority_fee_wei": 2000000000, "effective_gas_price_wei": 102000000000, "max_fee_per_gas_wei": 122000000000}, "execution_economics": {"gross_profit_token": 3000000000000000000, "gas_cost_token": 0, "flashloan_fee_token": 0, "protocol_cost_token": 0, "builder_tip_token": 0, "builder_tip_bps": 0, "builder_tip_paid_path": False, "execution_buffer_token": 0, "deterministic_net_token": 3000000000000000000, "gas_units": 100000, "gas_units_source": "validated", "gas_price_wei": 102000000000, "gas_price_basis": "expected_effective_eip1559", "gas_cost_native_wei": 0, "fee_model": "eip1559", "l1_data_fee_wei": 0, "l1_data_fee_source": "none_no_separate_l1_component", "native_price_usd": 3000.0, "native_price_source": "oracle", "profit_token_decimals": 18, "profit_token_price_usd": 1000.0, "net_profit_usd": 0.0},
            "economics_profitable": True,
            "root_token": TOKEN_A,
        }
        result = self.executor.submit(opp)
        self.assertTrue(result.success)
        self.assertEqual(result.outcome, "confirmed")
        self.assertEqual(result.gross_profit_confirmed_wei, 2 * W)
        from config import get_chain
        self.assertEqual(result.done_profit_token, get_chain(SEPOLIA).wrapped_native)
        # WETH-profit path → the tip the contract ACTUALLY pays (10% policy)
        self.assertEqual(result.builder_tip_paid_wei, 2 * W * 1000 // 10_000)
        self.assertEqual(result.owner_net_pnl_token_wei, 2 * W - 2 * W * 1000 // 10_000)
        self.assertEqual(result.gas_used, 300_000)
        self.assertEqual(result.effective_gas_price_wei, 2_000_000_000)
        self.assertEqual(result.gas_expenditure_native_wei, 300_000 * 2_000_000_000)

    def test_reverted_receipt_is_not_executed(self):
        self._direct(self._done_receipt(status=0))
        opp = _base_opp(chain_id=SEPOLIA, is_mempool=True, root_token=TOKEN_A)
        opp.metadata = {
            "is_mempool": True, "execution_simulated": True, "execution_ready": True,
            "execution_supported": True, "validated_profit_floor_wei": 3 * W,
            "validated_gas_units": 100_000, "validated_lender_mode": 1, "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1, "quote_returned": True, "fees_pip": [3000, 3000], "validation_block": 100, "validation_block_hash": "0x" + "ab" * 32, "quote_returned": True,
            "gas_fee_envelope": {"base_fee_wei": 100000000000, "priority_fee_wei": 2000000000, "effective_gas_price_wei": 102000000000, "max_fee_per_gas_wei": 122000000000}, "execution_economics": {"gross_profit_token": 3000000000000000000, "gas_cost_token": 0, "flashloan_fee_token": 0, "protocol_cost_token": 0, "builder_tip_token": 0, "builder_tip_bps": 0, "builder_tip_paid_path": False, "execution_buffer_token": 0, "deterministic_net_token": 3000000000000000000, "gas_units": 100000, "gas_units_source": "validated", "gas_price_wei": 102000000000, "gas_price_basis": "expected_effective_eip1559", "gas_cost_native_wei": 0, "fee_model": "eip1559", "l1_data_fee_wei": 0, "l1_data_fee_source": "none_no_separate_l1_component", "native_price_usd": 3000.0, "native_price_source": "oracle", "profit_token_decimals": 18, "profit_token_price_usd": 1000.0, "net_profit_usd": 0.0},
            "economics_profitable": True,
            "root_token": TOKEN_A,
        }
        result = self.executor.submit(opp)
        self.assertFalse(result.success)
        self.assertEqual(result.outcome, "reverted")

    def test_flashbots_acceptance_is_submitted_not_executed(self):
        # the default harness relay mock IS a flashbots acceptance
        opp = _base_opp(chain_id=SEPOLIA, is_mempool=True, root_token=TOKEN_A)
        opp.metadata = {
            "is_mempool": True, "execution_simulated": True, "execution_ready": True,
            "execution_supported": True, "validated_profit_floor_wei": 3 * W,
            "validated_gas_units": 100_000, "validated_lender_mode": 1, "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1, "quote_returned": True, "fees_pip": [3000, 3000], "validation_block": 100, "validation_block_hash": "0x" + "ab" * 32, "quote_returned": True,
            "gas_fee_envelope": {"base_fee_wei": 100000000000, "priority_fee_wei": 2000000000, "effective_gas_price_wei": 102000000000, "max_fee_per_gas_wei": 122000000000}, "execution_economics": {"gross_profit_token": 3000000000000000000, "gas_cost_token": 0, "flashloan_fee_token": 0, "protocol_cost_token": 0, "builder_tip_token": 0, "builder_tip_bps": 0, "builder_tip_paid_path": False, "execution_buffer_token": 0, "deterministic_net_token": 3000000000000000000, "gas_units": 100000, "gas_units_source": "validated", "gas_price_wei": 102000000000, "gas_price_basis": "expected_effective_eip1559", "gas_cost_native_wei": 0, "fee_model": "eip1559", "l1_data_fee_wei": 0, "l1_data_fee_source": "none_no_separate_l1_component", "native_price_usd": 3000.0, "native_price_source": "oracle", "profit_token_decimals": 18, "profit_token_price_usd": 1000.0, "net_profit_usd": 0.0},
            "economics_profitable": True,
            "root_token": TOKEN_A,
        }
        result = self.executor.submit(opp)
        self.assertFalse(result.success)                 # NOT reported as executed
        self.assertEqual(result.outcome, "submitted")

    def test_direct_without_receipt_is_unconfirmed_submission(self):
        self._direct(None)
        opp = _base_opp(chain_id=SEPOLIA, is_mempool=True, root_token=TOKEN_A)
        opp.metadata = {
            "is_mempool": True, "execution_simulated": True, "execution_ready": True,
            "execution_supported": True, "validated_profit_floor_wei": 3 * W,
            "validated_gas_units": 100_000, "validated_lender_mode": 1, "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1, "quote_returned": True, "fees_pip": [3000, 3000], "validation_block": 100, "validation_block_hash": "0x" + "ab" * 32, "quote_returned": True,
            "gas_fee_envelope": {"base_fee_wei": 100000000000, "priority_fee_wei": 2000000000, "effective_gas_price_wei": 102000000000, "max_fee_per_gas_wei": 122000000000}, "execution_economics": {"gross_profit_token": 3000000000000000000, "gas_cost_token": 0, "flashloan_fee_token": 0, "protocol_cost_token": 0, "builder_tip_token": 0, "builder_tip_bps": 0, "builder_tip_paid_path": False, "execution_buffer_token": 0, "deterministic_net_token": 3000000000000000000, "gas_units": 100000, "gas_units_source": "validated", "gas_price_wei": 102000000000, "gas_price_basis": "expected_effective_eip1559", "gas_cost_native_wei": 0, "fee_model": "eip1559", "l1_data_fee_wei": 0, "l1_data_fee_source": "none_no_separate_l1_component", "native_price_usd": 3000.0, "native_price_source": "oracle", "profit_token_decimals": 18, "profit_token_price_usd": 1000.0, "net_profit_usd": 0.0},
            "economics_profitable": True,
            "root_token": TOKEN_A,
        }
        result = self.executor.submit(opp)
        self.assertFalse(result.success)
        self.assertEqual(result.outcome, "submitted")

    def test_router_counts_only_confirmed_as_executed(self):
        """The router's executed count and lifecycle close ONLY on confirmed
        inclusion — relay acceptance alone never closes EXECUTED."""
        from execution_router import ExecutionRouter, OppSource, RoutedOpportunity
        tracker = MagicMock()
        router = ExecutionRouter(tracker, MagicMock())
        confirmed = SimpleNamespace(
            success=True, outcome="confirmed", tx_hash="0x1", profit_wei=W,
            gross_profit_confirmed_wei=2 * W, done_profit_token=WETH,
            owner_net_pnl_token_wei=2 * W - 2 * W // 10,
            gas_expenditure_native_wei=300_000 * 2_000_000_000,
            method="direct", lender="pool_flash_swap", gas_cost_usd=0.6,
        )
        submitted = SimpleNamespace(
            success=False, outcome="submitted", tx_hash="0x2", profit_wei=W,
            method="flashbots", lender="pool_flash_swap", gas_cost_usd=0.6,
        )
        opp = _base_opp(chain_id=SEPOLIA, root_token=WETH)
        with patch("tvl.token_price", return_value=3000.0), \
             patch("tvl.token_decimals", return_value=18), \
             patch("config.get_chain") as gc:
            gc.return_value = SimpleNamespace(wrapped_native=WETH)
            router._handle_result(RoutedOpportunity(opp=opp, source=OppSource.MEMPOOL,
                                                    priority=1.0, received_at=0.0), submitted)
        self.assertEqual(router.get_stats()["executed_count"], 0)
        tracker.close_executed.assert_not_called()       # NOT closed as executed
        with patch("tvl.token_price", return_value=3000.0), \
             patch("tvl.token_decimals", return_value=18), \
             patch("config.get_chain") as gc:
            gc.return_value = SimpleNamespace(wrapped_native=WETH)
            router._handle_result(RoutedOpportunity(opp=opp, source=OppSource.MEMPOOL,
                                                    priority=1.0, received_at=0.0), confirmed)
        self.assertEqual(router.get_stats()["executed_count"], 1)
        tracker.close_executed.assert_called_once()
        # owner/operator net PnL: (gross − tip) valued in USD minus actual gas
        close_args = tracker.close_executed.call_args[0]
        expected = ((2 * W - 2 * W // 10) / W) * 3000.0 - (300_000 * 2_000_000_000 / W) * 3000.0
        self.assertAlmostEqual(close_args[3], expected, places=6)


# ══════════════════════════════════════════════════════════════════════════════
# T13 — gas-estimation call counts per mode (WS-A)
# ══════════════════════════════════════════════════════════════════════════════

class TestGasEstimationCallCounts(unittest.TestCase):
    """T13: regression coverage for the number of gas-estimation calls per
    attempted lender mode, and the distinction between gas ESTIMATION
    (eth_estimateGas) and the separate FULL-TRANSACTION simulation (eth_call)."""

    def _validate(self, opp, *, select_mode=0, quote_raises=None):
        validator, captured = _validator_fixture(quote_raises=quote_raises)
        with patch("validation.opportunity.select_lender",
                   return_value=LenderChoice(select_mode == 0, select_mode,
                                             "balancer" if select_mode == 0 else "pool_flash_swap")), \
             patch("validation.opportunity.recorded_agent_address", return_value=FAKE_AGENT):
            result = validator.validate(opp, block_number=100)
        return result, captured

    def test_mempool_mode_counts(self):
        """ONE attempted mode (1): 1 yieldOut quote + 1 estimate_gas + 1
        final full-transaction eth_call."""
        result, c = self._validate(_validation_opp(is_mempool=True), select_mode=1)
        self.assertTrue(result.ok)
        self.assertEqual(len(c["yieldOut_calls"]), 1)
        self.assertEqual(c["estimate_gas_calls"], 1)
        self.assertEqual(c["eth_call_calls"], 1)

    def test_ordinary_two_modes_when_first_quote_reverts(self):
        """Mode 0's quote reverts → no estimation for THAT mode; mode 1 is
        attempted: yieldOut ×2 total, estimate ×1, final simulation ×1.
        Estimation is never wasted on a mode whose quote failed."""
        result, c = self._validate(_validation_opp(is_mempool=False), select_mode=0,
                                   quote_raises=RuntimeError("quote reverted"))
        self.assertTrue(result.ok)                        # mode-1 fallback succeeded
        self.assertEqual(result.lender_mode, 1)
        self.assertEqual(len(c["yieldOut_calls"]), 2)     # one per attempted mode
        self.assertEqual(c["estimate_gas_calls"], 1)      # only for mode 1
        self.assertEqual(c["eth_call_calls"], 1)
        self.assertEqual([e["mode"] for e in result.mode_attempts], [0, 1])
        self.assertEqual(result.mode_attempts[0]["stage_failed"], "quote_call")

    def test_estimation_and_simulation_are_distinct_steps(self):
        """A successful mode: BOTH an eth_estimateGas (the gas gate) AND a
        separate full-transaction eth_call (the explicit final simulation of
        the exact data) — neither is skipped, neither is double-counted."""
        result, c = self._validate(_validation_opp(is_mempool=True), select_mode=1)
        self.assertTrue(result.ok)
        self.assertGreaterEqual(c["estimate_gas_calls"], 1)
        self.assertGreaterEqual(c["eth_call_calls"], 1)
        self.assertEqual(c["estimate_gas_calls"], c["eth_call_calls"])


if __name__ == "__main__":
    unittest.main()
