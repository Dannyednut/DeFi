"""DSS-WO-ENG-018-R2 — Close Remaining Execution-Economics Gaps.

Deterministic, offline tests for the R2 corrections on PR #10 (branch
work/dss-eng-018-economics-integrity, base 02e8945):

  R2-A — Balancer flash-loan fee uses the Vault's FixedPoint.mulUp CEILING
         arithmetic (never understates the repayment fee): exact division,
         non-zero remainder, zero fee, smallest one-unit-difference amounts,
         lookup failures unresolved.
  R2-B — the ordinary detector path constructs the FINAL transaction from
         the VALIDATED candidate evidence (amount-selection policy, mode,
         route, fees, floor, tip) — never stale discovery output; four
         required regressions incl. discovery-mode-0/validation-mode-1 and
         a fail-closed evidence mismatch.
  R2-C — final construction consumes the SAME normalized route-fee evidence
         (validation.route_evidence.route_fees_pip); non-integral fees are
         rejected, protocol evidence must align exactly with pool count.
  R2-D — economics prices are CURRENT MARKET EVIDENCE with provenance
         (source + timestamp from the EXISTING oracle); config-seeded,
         stale and unprovenanced prices are rejected; five required tests.

EXECUTE_ONCHAIN is armed inside the executor harnesses only, as in the
ENG-018/R1 suites; every boundary is mocked. No signing, no broadcasting.
"""
from __future__ import annotations

import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

W = 10 ** 18

WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
TOKEN_A = "0x" + "aa" * 20
TOKEN_B = "0x" + "bb" * 20
POOL_1 = "0x" + "11" * 20
POOL_2 = "0x" + "22" * 20
FAKE_ARB = "0x" + "99" * 20
FAKE_AGENT = "0x" + "44" * 20
BALANCER_VAULT = "0xBA12222222228d8Ba445958a75a0704d566BF2C8"
COLLECTOR = "0x" + "77" * 20

from config import CHAINS
from logger import Opportunity, OppType, ArbKind
from executor.lender import (
    balancer_flash_loan_fee, balancer_flash_loan_fee_wad, balancer_flash_loan_fee_amount,
)
from executor.executor import ArbExecutor
from executor.relay import RelayResult
from validation.route_evidence import route_fees_pip, route_protocol_evidence
from validation.opportunity import OpportunityValidator
from optimizer.opportunity_economics import enrich
from prices import PriceOracle
import tvl

ETHEREUM = 1


# ══════════════════════════════════════════════════════════════════════════════
# R2-A — Vault mulUp ceiling arithmetic
# ══════════════════════════════════════════════════════════════════════════════

def _balancer_w3(*, vault_raises=False, collector_zero=False,
                 collector_raises=False, wad=int(5e15)):  # 0.5% default
    class FakeVaultFunctions:
        def getProtocolFeesCollector(self):
            class P:
                def call(self):
                    if vault_raises:
                        raise RuntimeError("vault rpc down")
                    return COLLECTOR if not collector_zero else "0x" + "00" * 20
            return P()

    class FakeCollectorFunctions:
        def getFlashLoanFeePercentage(self):
            class P:
                def call(self):
                    if collector_raises:
                        raise RuntimeError("collector rpc down")
                    return wad
            return P()

    class FakeContract:
        def __init__(self, kind):
            if kind == "vault":
                self.functions = FakeVaultFunctions()
            else:
                self.functions = FakeCollectorFunctions()

    w3 = MagicMock()
    calls = []

    def contract_factory(address=None, abi=None):
        calls.append(str(address))
        kind = "vault" if str(address).lower() == BALANCER_VAULT.lower() else "collector"
        return FakeContract(kind)

    w3.eth.contract.side_effect = contract_factory
    w3._calls = calls
    return w3


class TestBalancerMulUpCeiling(unittest.TestCase):
    """R2-A: the fee amount reproduces FixedPoint.mulUp — ceil(a×w/1e18)."""

    WAD = 5_000_000_000_000_000  # 0.5%

    def test_product_exactly_divisible(self):
        # 2_000_000 × 0.005 = 10_000 exactly — no rounding bump
        self.assertEqual(balancer_flash_loan_fee_amount(2_000_000, self.WAD), 10_000)
        self.assertEqual(
            balancer_flash_loan_fee_amount(2_000_000, self.WAD),
            (2_000_000 * self.WAD) // 10**18,
        )
        # a larger exact product stays exact
        self.assertEqual(balancer_flash_loan_fee_amount(2 * 10**18, self.WAD), 10**16)

    def test_nonzero_remainder_rounds_up(self):
        # 1_999_999 × 0.005 = 9_999.995 → mulUp = 10_000 (a floor would give 9_999)
        self.assertEqual(balancer_flash_loan_fee_amount(1_999_999, self.WAD), 10_000)
        self.assertEqual(
            balancer_flash_loan_fee_amount(1_999_999, self.WAD),
            -(-(1_999_999 * self.WAD) // 10**18),
        )

    def test_zero_fee_is_zero(self):
        self.assertEqual(balancer_flash_loan_fee_amount(10**21, 0), 0)
        self.assertEqual(
            balancer_flash_loan_fee(_balancer_w3(wad=0), ETHEREUM).numerator, 0)

    def test_smallest_amounts_expose_the_one_unit_difference(self):
        # a=1, w=1: product 1 → mulUp = 1; a floor division would return 0
        self.assertEqual(balancer_flash_loan_fee_amount(1, 1), 1)
        self.assertEqual((1 * 1) // 10**18, 0)          # the floor's wrong answer
        # a=1, w=0.5% → 0.005 → mulUp = 1 (floor would give 0)
        self.assertEqual(balancer_flash_loan_fee_amount(1, self.WAD), 1)
        # a=1_999_999_999_999_999_999, w=1 → ceil = 2 (floor 1)
        self.assertEqual(balancer_flash_loan_fee_amount(10**18 - 1, 1), 1)

    def test_lookup_failures_remain_unresolved(self):
        self.assertIsNone(balancer_flash_loan_fee_wad(_balancer_w3(vault_raises=True), ETHEREUM))
        self.assertIsNone(balancer_flash_loan_fee_wad(_balancer_w3(collector_raises=True), ETHEREUM))
        self.assertIsNone(balancer_flash_loan_fee_wad(_balancer_w3(collector_zero=True), ETHEREUM))
        self.assertIsNone(balancer_flash_loan_fee(_balancer_w3(vault_raises=True), ETHEREUM))

    def test_economics_never_understates_the_repayment(self):
        """enrich mode-0 loan cost uses the mulUp amount — the priced fee is
        never below the Vault's actual charge."""
        opp = Opportunity(
            opp_type=OppType.DEX_SPREAD, chain_id=ETHEREUM, arb_kind=ArbKind.CYCLE,
            block_number=100, tokens=[WETH, TOKEN_B, WETH], pools=[POOL_1, POOL_2],
            fees=[3000, 3000], dexes=["uniswap_v2", "uniswap_v2"],
            competition_level="low", simulation_profit_wei=0,
            metadata={
                "validated_profit_floor_wei": 10 * W,
                "validated_gas_units": 300_000,
                "gas_price_wei": 2_000_000_000,
                "root_token": WETH,
                "validated_lender_mode": 0,
                "quote_amount_in_raw": 1_999_999,   # remainder product
                "balancer_flash_loan_fee_wad": self.WAD,
            },
        )
        with patch("optimizer.opportunity_economics.token_price_evidence",
                   return_value={"price_usd": 3000.0, "source": "binance",
                                 "timestamp": time.time(), "age_seconds": 0.0}), \
             patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=18):
            out = enrich(opp)
        econ = out.metadata["execution_economics"]
        self.assertEqual(econ["flashloan_fee_token"], 10_000)   # mulUp, not 9_999


# ══════════════════════════════════════════════════════════════════════════════
# R2-B — ordinary path constructs from the VALIDATED candidate evidence
# ══════════════════════════════════════════════════════════════════════════════

ECON = {
    "gross_profit_token": 2 * W, "gas_cost_token": 0, "flashloan_fee_token": 0,
    "protocol_cost_token": 0, "builder_tip_token": 0, "builder_tip_bps": 0,
    "builder_tip_paid_path": False, "execution_buffer_token": 0,
    "deterministic_net_token": 2 * W, "gas_units": 100_000,
    "gas_units_source": "validated", "gas_price_wei": 102_000_000_000,
    "gas_price_basis": "expected_effective_eip1559", "gas_cost_native_wei": 0,
    "fee_model": "eip1559", "l1_data_fee_wei": 0,
    "l1_data_fee_source": "none_no_separate_l1_component",
    "native_price_usd": 3000.0, "native_price_source": "oracle",
    "profit_token_decimals": 18, "profit_token_price_usd": 3000.0,
    "net_profit_usd": 30.0,
}
ENVELOPE = {"base_fee_wei": 100_000_000_000, "priority_fee_wei": 2_000_000_000,
            "effective_gas_price_wei": 102_000_000_000, "max_fee_per_gas_wei": 122_000_000_000}


def _discovery_ad_tuple(amount_in=2_000_000, mode=0):
    """Discovery output shape (detectors/cycles.py): the mode-0 yieldOut
    tuple the executor used to consume — (amountIn, minProfit, tokens,
    pools, fees, tokenIn, mode)."""
    return (amount_in, 0,
            [WETH, TOKEN_B, WETH], [POOL_1, POOL_2], [3000, 3000], WETH, mode)


def _ordinary_opp(*, validated_mode=1, validated_amount=2_500_000,
                  quote_mode=None, discovery=True, extra=None):
    opp = Opportunity(
        opp_type=OppType.DEX_SPREAD, chain_id=ETHEREUM, arb_kind=ArbKind.CYCLE,
        block_number=100, tokens=[WETH, TOKEN_B, WETH], pools=[POOL_1, POOL_2],
        fees=[3000, 3000], dexes=["uniswap_v2", "uniswap_v2"],
        estimated_profit_usd=30.0, net_profit_usd=30.0, gas_cost_usd=1.0,
        competition_level="low", simulation_profit_wei=0,
        metadata={
            "detector": "cycles", "arb_kind": "cycle",
            "execution_simulated": True, "execution_ready": True,
            "execution_supported": True,
            "validated_profit_floor_wei": 700_000,
            "validated_gas_units": 100_000,
            "validated_lender_mode": validated_mode,
            "validated_lender": "pool_flash_swap" if validated_mode == 1 else "balancer",
            "quote_amount_in_raw": validated_amount,
            "quote_amount_in_mode": validated_mode if quote_mode is None else quote_mode,
            "validation_block": 100,
            "validation_block_hash": "0x" + "ab" * 32, "quote_returned": True,
            # mode-0 repayment economics: the validated fee WAD evidence
            "balancer_flash_loan_fee_wad": 5_000_000_000_000_000,
            "fees_pip": [3000, 3000],
            "gas_price_wei": 102_000_000_000,
            "gas_fee_envelope": dict(ENVELOPE),
            "execution_economics": dict(ECON),
            "economics_profitable": True,
            "root_token": WETH,
            **({"arb_data": _discovery_ad_tuple()} if discovery else {}),
            **({"optimal_amount_in": 1_000_000} if not discovery else {}),
            **(extra or {}),
        },
    )
    return opp


class _OrdinaryHarness:
    def arm(self):
        self._original = CHAINS[ETHEREUM].arb_exec_address
        CHAINS[ETHEREUM].arb_exec_address = FAKE_ARB
        self._env = patch.dict(os.environ, {"EXECUTE_ONCHAIN": "true"})
        self._env.start()
        self.audit = patch("executor.executor.execution_audit.record_execution",
                           MagicMock()).start()
        patch("executor.executor.get_sender", return_value=FAKE_AGENT).start()
        self.build_tx = patch("executor.executor.build_execute_tx",
                              return_value={"to": FAKE_ARB, "value": 0,
                                            "data": "0xdeadbeef"}).start()
        self.sign = patch("executor.executor.sign_transaction",
                          return_value=b"\x01\x02\x03").start()
        self.relay = patch("executor.executor.relay_transaction",
                           return_value=RelayResult(success=True, tx_hash="0xabc",
                                                    method="flashbots")).start()
        self.verify_mode = patch("executor.executor.verify_lender_mode",
                                 return_value=True).start()
        self.executor = ArbExecutor(MagicMock(), chain_id=ETHEREUM)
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
        _native_addr = _gc(ETHEREUM).wrapped_native
        def _fresh_ev(addr, _pp=3000.0):
            is_native = str(addr).lower() == str(_native_addr).lower()
            p = 3000.0 if is_native else _pp
            return {"price_usd": p, "source": "binance",
                    "timestamp": time.time(), "age_seconds": 1.0, "sources": []}
        patch("executor.executor.token_price_evidence",
              side_effect=_fresh_ev).start()
        self.executor.use_flashbots = False

    def disarm(self):
        self._env.stop()
        CHAINS[ETHEREUM].arb_exec_address = self._original

    def built_arb_data(self):
        self.build_tx.assert_called_once()
        return self.build_tx.call_args.kwargs["arb_data"]


class TestOrdinaryValidatedConstruction(unittest.TestCase, _OrdinaryHarness):
    """R2-B: the transaction ultimately built has the same amount-selection
    policy, lender mode, tokens, pools, fees, profit floor and builder tip
    as the validated and simulated candidate — never discovery output."""

    def setUp(self):
        self.arm()
        self.addCleanup(self.disarm)

    def test_case1_discovery_mode0_validated_mode0(self):
        """Discovery mode 0, validation mode 0: the built tx carries the
        validated policy — amountIn = 0, mode 0, validated floor."""
        opp = _ordinary_opp(validated_mode=0)
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        ad = self.built_arb_data()
        self.assertEqual(ad["amountIn"], 0)              # validated selection policy
        self.assertNotEqual(ad["amountIn"], 2_000_000)   # NOT the discovery amount
        self.assertEqual(ad["mode"], 0)                  # validated lender mode
        self.assertEqual(ad["minProfit"], 700_000)       # validated floor
        self.assertEqual(ad["fees"], [3000, 3000])       # normalized fee array
        self.assertEqual([str(t).lower() for t in ad["tokens"]],
                         [WETH, TOKEN_B, WETH])
        self.assertEqual([str(p).lower() for p in ad["pools"]], [POOL_1, POOL_2])
        self.assertEqual(self.build_tx.call_args.kwargs["builder_tip_bps"],
                         1000)                           # shared policy tip

    def test_case2_discovery_mode0_validated_mode1(self):
        """THE mismatch the R2 review found: discovery stored a mode-0
        amount, validation selected and validated mode 1 — the final tx
        must be mode 1 with the validated selection policy, not the
        discovery amount restamped with a different mode."""
        opp = _ordinary_opp(validated_mode=1)
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        ad = self.built_arb_data()
        self.assertEqual(ad["mode"], 1)                  # the VALIDATED mode
        self.assertEqual(ad["amountIn"], 0)              # the validated policy
        self.assertNotEqual(ad["amountIn"], 2_000_000)   # NOT discovery's mode-0 amount
        self.assertEqual(ad["minProfit"], 700_000)
        self.assertEqual(ad["fees"], [3000, 3000])
        self.assertEqual(self.verify_mode.call_args.args[3], 2_500_000)  # feasibility checked
        #                                   ↑ against the VALIDATED amount

    def test_case3_no_discovery_arb_data_optimizer_fallback(self):
        """No discovery arb_data (optimizer-fallback candidate): the same
        validated-evidence construction applies — nothing invented."""
        opp = _ordinary_opp(validated_mode=1, discovery=False)
        self.assertIsNone(opp.metadata.get("arb_data"))
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        ad = self.built_arb_data()
        self.assertEqual(ad["amountIn"], 0)
        self.assertEqual(ad["mode"], 1)
        self.assertEqual(ad["minProfit"], 700_000)
        self.assertEqual(ad["fees"], [3000, 3000])

    def test_case4_evidence_mismatch_fails_closed(self):
        """A mixed-evidence mismatch (quote resolved under a DIFFERENT mode
        than the validated lender mode) must fail closed — no construction,
        no signing, no submission."""
        opp = _ordinary_opp(validated_mode=1, quote_mode=0)   # stale mix
        result = self.executor.submit(opp)
        self.assertIsNone(result)
        self.build_tx.assert_not_called()
        self.sign.assert_not_called()
        self.relay.assert_not_called()

    def test_case4b_state_mismatch_fails_closed(self):
        """The validated mode is no longer feasible for the validated amount
        (execution-relevant state changed) — fail closed, no substitution."""
        opp = _ordinary_opp(validated_mode=0)
        with patch("executor.executor.verify_lender_mode", return_value=False):
            result = self.executor.submit(opp)
        self.assertIsNone(result)
        self.build_tx.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# R2-C — one normalized fee array end to end
# ══════════════════════════════════════════════════════════════════════════════

class TestOneNormalizedFeeArrayEndToEnd(unittest.TestCase, _OrdinaryHarness):
    """R2-C: final construction consumes route_fees_pip — the same evidence
    validation and adversarial simulation use."""

    def setUp(self):
        self.arm()
        self.addCleanup(self.disarm)

    def test_opp_fees_only_evidence_uses_the_same_array(self):
        """Fee evidence supplied through ``opp.fees`` (no fees_pip metadata)
        is normalized to the EXACT same ordered array end to end."""
        opp = _ordinary_opp(validated_mode=1, discovery=False)
        del opp.metadata["fees_pip"]          # remove the metadata source
        opp.fees = [30, 30]                   # raw bps on the object
        self.assertEqual(route_fees_pip(opp), [3000, 3000])
        result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        ad = self.built_arb_data()
        self.assertEqual(ad["fees"], [3000, 3000])   # same array as validation used

    def test_non_integral_fees_rejected_not_truncated(self):
        route_evidence_cases = [
            ([30.5, 30], None),          # float fraction — rejected
            (["30.5", 30], None),        # string fraction — rejected
            ([30.0, 30.0], [3000, 3000]),  # integral float — accepted
        ]
        for fees, expected in route_evidence_cases:
            opp = _ordinary_opp(validated_mode=1, discovery=False)
            del opp.metadata["fees_pip"]
            opp.fees = fees
            self.assertEqual(route_fees_pip(opp), expected, msg=repr(fees))
        # and the executor refuses a route whose evidence is non-integral
        opp = _ordinary_opp(validated_mode=1, discovery=False)
        del opp.metadata["fees_pip"]
        opp.fees = [30.5, 30]
        result = self.executor.submit(opp)
        self.assertIsNone(result)
        self.build_tx.assert_not_called()

    def test_protocol_evidence_must_align_exactly(self):
        opp = _ordinary_opp(validated_mode=1, discovery=False)
        opp.metadata["protocols"] = ["uniswap_v2"]           # 1 entry, 2 pools
        self.assertIsNone(route_protocol_evidence(opp))
        opp.metadata["protocols"] = ["uniswap_v2", "uniswap_v3", "uniswap_v2"]  # 3 entries
        self.assertIsNone(route_protocol_evidence(opp))
        opp.metadata["protocols"] = ["uniswap_v2", "uniswap_v2"]                # exact
        self.assertEqual(route_protocol_evidence(opp), ["uniswap_v2", "uniswap_v2"])

    def test_validator_rejects_misaligned_protocol_evidence_pre_quote(self):
        """The execution precheck fails closed on misaligned evidence."""
        opp = _ordinary_opp(validated_mode=1, discovery=False)
        opp.metadata["protocols"] = ["uniswap_v2"]           # misaligned
        validator = OpportunityValidator.__new__(OpportunityValidator)
        validator.w3 = MagicMock()
        validator.w3.to_checksum_address = lambda v: v
        validator.w3.eth.block_number = 100          # same block — no staleness
        validator.w3.eth.get_block.return_value = {"number": 100, "hash": "0x" + "b" * 32}
        validator.chain_id = ETHEREUM
        validator.address = FAKE_ARB
        fake_contract = MagicMock()
        fake_contract.functions.yieldOut = MagicMock(
            side_effect=AssertionError("must be rejected BEFORE any quote"))
        validator.contract = fake_contract
        with patch("validation.opportunity.recorded_agent_address",
                   return_value=FAKE_AGENT):
            result = validator.validate(opp, block_number=100)
        self.assertFalse(result.ok)
        self.assertIn("protocol/version evidence", result.reason)
        self.assertFalse(result.quote_attempted)


# ══════════════════════════════════════════════════════════════════════════════
# R2-D — price freshness and provenance at the economics boundary
# ══════════════════════════════════════════════════════════════════════════════

def _oracle_with_cache(entries: dict) -> PriceOracle:
    """An offline PriceOracle carrying ONLY the given cache entries:
    addr -> (price, fetched_at, {source: (price, ts)}). No network, no
    refresh task — get_price_with_sources reads the cache directly."""
    o = PriceOracle.__new__(PriceOracle)
    o._cache = dict(entries)
    o._wrapped_native = WETH
    o._pending_addrs = set()   # get_price() schedules refreshes here
    o.refresh_price_sync = lambda a: False   # offline tests: no network refresh
    return o


def _ev(price):
    return {"price_usd": price, "source": "binance",
            "timestamp": time.time(), "age_seconds": 0.0}


class TestPriceFreshnessAndProvenance(unittest.TestCase):
    """R2-D: economics consume only current, market-provenanced prices."""

    def _enrich(self, opp):
        # TOKEN_A has no static decimals override — supply it as graph
        # metadata evidence would; the tests exercise the PRICE boundary.
        with patch("optimizer.opportunity_economics.token_decimals_or_none",
                   return_value=18):
            return enrich(opp)     # production path — NO explicit price override

    def _oracle_evidence_opp(self, *, root=TOKEN_A):
        return Opportunity(
            opp_type=OppType.DEX_SPREAD, chain_id=ETHEREUM, arb_kind=ArbKind.CYCLE,
            block_number=100, tokens=[WETH, TOKEN_B, WETH], pools=[POOL_1, POOL_2],
            fees=[3000, 3000], dexes=["uniswap_v2", "uniswap_v2"],
            competition_level="low", simulation_profit_wei=0,
            metadata={
                "validated_profit_floor_wei": 10 * W,
                "validated_gas_units": 300_000,
                "gas_price_wei": 2_000_000_000,
                "root_token": root,
                "validated_lender_mode": 1,
            },
        )

    def _install_oracle(self, oracle):
        p = patch("tvl._oracle", oracle)
        p.start()
        self.addCleanup(p.stop)

    def test_1_fresh_market_price_accepted(self):
        now = time.time()
        oracle = _oracle_with_cache({
            WETH: (3000.0, now, {"binance": (3000.0, now)}),
            TOKEN_A: (1000.0, now, {"binance": (1000.0, now)}),
        })
        self._install_oracle(oracle)
        out = self._enrich(self._oracle_evidence_opp())
        self.assertEqual(out.metadata["economics_status"], "resolved")
        econ = out.metadata["execution_economics"]
        self.assertEqual(econ["native_price_usd"], 3000.0)
        self.assertEqual(econ["native_price_source"], "oracle:binance")
        self.assertIsNotNone(econ["native_price_timestamp"])
        self.assertEqual(econ["profit_token_price_source"], "binance")
        self.assertEqual(econ["profit_token_price_usd"], 1000.0)

    def test_2_expired_cache_rejected_even_though_get_price_serves_it(self):
        stale_ts = time.time() - 120.0     # TTL is 60s — twice expired
        oracle = _oracle_with_cache({
            WETH: (3000.0, stale_ts, {"binance": (3000.0, stale_ts)}),
            TOKEN_A: (1000.0, stale_ts, {"binance": (1000.0, stale_ts)}),
        })
        self._install_oracle(oracle)
        # the trap: get_price() STILL returns the stale value
        self.assertEqual(oracle.get_price(WETH), 3000.0)
        self.assertIsNone(tvl.token_price_evidence(WETH))
        out = self._enrich(self._oracle_evidence_opp())
        self.assertEqual(out.metadata["economics_status"], "unresolved")
        self.assertIn("not current market evidence",
                      out.metadata["economics_unresolved_reason"])

    def test_3_configuration_only_native_price_rejected(self):
        now = time.time()
        oracle = _oracle_with_cache({
            # the constructor's seeding: wrapped-native from configuration
            WETH: (3000.0, now, {"config": (3000.0, now)}),
            TOKEN_A: (1000.0, now, {"binance": (1000.0, now)}),
        })
        self._install_oracle(oracle)
        self.assertIsNone(tvl.token_price_evidence(WETH))   # config ≠ market evidence
        out = self._enrich(self._oracle_evidence_opp())     # profit token is fresh-market
        self.assertEqual(out.metadata["economics_status"], "unresolved")
        self.assertIn("current native-token price unavailable",
                      out.metadata["economics_unresolved_reason"])

    def test_4_fresh_native_stale_profit_token_rejected(self):
        now = time.time()
        stale = now - 300.0
        oracle = _oracle_with_cache({
            WETH: (3000.0, now, {"binance": (3000.0, now)}),          # fresh
            TOKEN_A: (1000.0, stale, {"binance": (1000.0, stale)}),   # stale
        })
        self._install_oracle(oracle)
        out = self._enrich(self._oracle_evidence_opp())
        self.assertEqual(out.metadata["economics_status"], "unresolved")
        self.assertIn("not current market evidence",
                      out.metadata["economics_unresolved_reason"])

    def test_5_missing_oracle_evidence_remains_unresolved(self):
        out = self._enrich(self._oracle_evidence_opp())
        self.assertEqual(out.metadata["economics_status"], "unresolved")
        self.assertIn("not current market evidence",
                      out.metadata["economics_unresolved_reason"])


if __name__ == "__main__":
    unittest.main()
