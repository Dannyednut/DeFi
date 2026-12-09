"""DSS-WO-ENG-018-R1 — Execution-Economics Evidence Alignment.

The 15 required offline tests. Deterministic mocks only — no live RPC, no
signing, no broadcasting, no deployment. `EXECUTE_ONCHAIN` safety mirrors the
ENG-018 harness: executor-level tests arm the master switch inside the test
environment and mock every downstream boundary.

Coverage map (work-order numbering):
  T1  Vault → ProtocolFeesCollector lookup + exact WAD conversion (+ rounding)
      of the PRODUCTION helper, incl. lookup failures          (R1-A)
  T2  real PendingOpportunity fee-array propagation through
      to_opportunity → validator → adversarial                  (R1-B)
  T3  mempool amount-selection policy identical between the
      adversarial candidate and the final transaction           (R1-C)
  T4  V2 fee mismatch checked on actual route evidence          (R1-B)
  T5  adversarial gas units affect canonical economics          (R1-D)
  T6  validation gas estimation uses the actual builder-tip bps (R1-D)
  T7  final Flashbots gas evidence triggers a profitability
      re-check before signing                                   (R1-D)
  T8  Base L1 data cost included once in preflight AND receipt  (R1-E)
  T9  Arbitrum L1/L2 accounting reconciles without double-count (R1-E)
  T10 builder and economics use the SAME carried fee envelope   (R1-F)
  T11 priority-fee fallback respects chain-specific caps        (R1-F)
  T12 fee envelope cannot exceed the break-even fee budget      (R1-F)
  T13 native-token USD price is current oracle evidence         (R1-G)
  T14 zero-decimal token evidence accepted                      (R1-G)
  T15 confirmed PnL reconciles token profit, tip and total
      actual native fee expenditure                             (R1-E)
"""
from __future__ import annotations

import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

W = 10 ** 18

def _price_ev(price=3000.0):
    """R2 §R2-D price-evidence shape the enrich boundary consumes."""
    if price is None:
        return None
    return {"price_usd": price, "source": "binance",
            "timestamp": time.time(), "age_seconds": 0.0}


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
from executor.builder import estimate_fee_envelope, build_execute_tx, builder_tip_bps_for
from validation.opportunity import OpportunityValidator
from validation.route_evidence import route_fees_pip, route_fee_evidence_status
from executor.executor import ArbExecutor
from executor.relay import RelayResult
from optimizer.opportunity_economics import enrich, EconomicsConfig

ETHEREUM = 1
BASE = 8453
ARBITRUM = 42161
SEPOLIA = 11155111


# ══════════════════════════════════════════════════════════════════════════════
# T1 — R1-A: production fee helper against the real interface shape
# ══════════════════════════════════════════════════════════════════════════════

def _balancer_w3(*, vault_raises=False, collector_zero=False,
                 collector_raises=False, wad=int(5e14)):  # 0.05% default
    """A fake Web3 exposing the REAL two-contract interface shape:
    Vault.getProtocolFeesCollector() → collector address; collector
    .getFlashLoanFeePercentage() → WAD uint256."""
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
            self._kind = kind
            if kind == "vault":
                self.functions = FakeVaultFunctions()
            else:
                self.functions = FakeCollectorFunctions()

    seen = {}

    class FakeW3:
        def to_checksum_address(self, v):
            return v

        def eth(self):  # pragma: no cover — attribute access only
            raise AssertionError

        class eth:  # noqa: N801 — container for contract factory
            pass

    w3 = MagicMock()
    calls = []

    def contract_factory(address=None, abi=None):
        calls.append(str(address))
        kind = "vault" if str(address).lower() == BALANCER_VAULT.lower() else "collector"
        return FakeContract(kind)

    w3.eth.contract.side_effect = contract_factory
    w3._calls = calls
    return w3


class TestBalancerProtocolFeesCollectorFee(unittest.TestCase):
    """T1: the production helper walks Vault → ProtocolFeesCollector and
    converts the WAD fee with EXACT rational arithmetic — never floats."""

    def test_vault_returns_collector_then_wad_fee(self):
        w3 = _balancer_w3(wad=int(5e14))
        from fractions import Fraction
        frac = balancer_flash_loan_fee(w3, ETHEREUM)
        self.assertIsNotNone(frac)
        self.assertEqual(frac, Fraction(500_000_000_000_000, 10**18))  # 1/2000
        self.assertEqual(float(frac), 5e-4)
        # the Vault contract was queried for the collector; the collector
        # contract for the fee — the REAL interface shape
        self.assertEqual(len(w3._calls), 2)
        self.assertEqual(w3._calls[0].lower(), BALANCER_VAULT.lower())
        self.assertEqual(w3._calls[1].lower(), COLLECTOR.lower())

    def test_zero_fee_is_exact_zero(self):
        from fractions import Fraction
        frac = balancer_flash_loan_fee(_balancer_w3(wad=0), ETHEREUM)
        self.assertEqual(frac, Fraction(0, 10**18))
        self.assertEqual(balancer_flash_loan_fee_amount(10**21, 0), 0)

    def test_positive_fee_amount_uses_vault_mulUp_ceiling(self):
        # Vault FixedPoint.mulUp: amount × feeWAD / 1e18 rounds UP — the
        # searcher's repayment cost is never understated (R2 §R2-A).
        wad = 5_000_000_000_000_000  # 0.5% as WAD
        # product with a non-zero remainder: 1_999_999 × 0.005 = 9_999.995
        self.assertEqual(balancer_flash_loan_fee_amount(1_999_999, wad), 10_000)
        # product exactly divisible: 2_000_000 × 0.005 = 10_000
        self.assertEqual(balancer_flash_loan_fee_amount(2_000_000, wad), 10_000)
        # smallest amounts that expose the ONE-UNIT difference vs a floor
        self.assertEqual(balancer_flash_loan_fee_amount(1, 1), 1)          # floor would give 0
        self.assertEqual(balancer_flash_loan_fee_amount(1, wad), 1)        # 0.005 → ceil 1
        self.assertEqual(balancer_flash_loan_fee_amount(2_000_000, wad) -
                         ((2_000_000 * wad) // 10**18), 0)                 # exact division: no bump
        # exactness at a scale where floats drift
        big_amount = 10**24 + 12345
        self.assertEqual(balancer_flash_loan_fee_amount(big_amount, wad),
                         -(-(big_amount * wad) // 10**18))

    def test_failed_vault_lookup_is_unresolved(self):
        self.assertIsNone(balancer_flash_loan_fee_wad(_balancer_w3(vault_raises=True), ETHEREUM))
        self.assertIsNone(balancer_flash_loan_fee(_balancer_w3(vault_raises=True), ETHEREUM))

    def test_failed_collector_lookup_is_unresolved(self):
        self.assertIsNone(balancer_flash_loan_fee_wad(_balancer_w3(collector_raises=True), ETHEREUM))

    def test_zero_collector_address_is_unresolved(self):
        self.assertIsNone(balancer_flash_loan_fee_wad(_balancer_w3(collector_zero=True), ETHEREUM))

    def test_wad_helper_returns_the_raw_fixed_point_integer(self):
        self.assertEqual(balancer_flash_loan_fee_wad(_balancer_w3(wad=7_000_000_000_000_000), ETHEREUM),
                         7_000_000_000_000_000)


# ══════════════════════════════════════════════════════════════════════════════
# T2/T3/T4 — real PendingOpportunity route evidence (R1-B / R1-C)
# ══════════════════════════════════════════════════════════════════════════════

def _real_mempool_pending(*, fees_bps=(30, 30), protocols=("uniswap_v2", "uniswap_v2")):
    """A REAL PendingOpportunity.to_opportunity() result — the exact shape the
    mempool pipeline emits (fees on the object, no fee metadata)."""
    from mempool.simulator import PendingOpportunity
    from graph import TokenGraph, PoolEdge

    pend = PendingOpportunity(
        trigger_tx_hash="0x" + "ee" * 32,
        trigger_router="0x" + "e0" * 20,
        trigger_dex="uniswap_v2",
        pending_seen_at=0.0,
        affected_pool=POOL_1,
        token_in=WETH,
        token_out=TOKEN_A,
        simulated_amount_in=10**18,
        reserve_in_before=100 * W,
        reserve_out_before=200_000 * W,
        reserve_in_after=101 * W,
        reserve_out_after=198_000 * W,
        price_impact_pct=1.0,
        opp_type="DEX_SPREAD",
        arb_tokens=[WETH, TOKEN_A, WETH],
        arb_pools=[POOL_1, POOL_2],
        fees=list(fees_bps),
        arb_dexes=list(protocols),
        profit_in_token=0.01,
        profit_token_symbol="WETH",
        profit_token_addr=WETH,
    )
    g = TokenGraph(w3=None, chain_id=1)
    edges = []
    for pool, proto in zip((POOL_1, POOL_2), protocols):
        edges.append(PoolEdge(pool, "UniswapV2", WETH, TOKEN_A, 100 * W, 200_000 * W, 30, 2,
                              tvl_usd=1_000_000, protocol=proto,
                              pool_token0=WETH, pool_token1=TOKEN_A))
        edges.append(PoolEdge(pool, "UniswapV2", TOKEN_A, WETH, 200_000 * W, 100 * W, 30, 2,
                              tvl_usd=1_000_000, protocol=proto,
                              pool_token0=WETH, pool_token1=TOKEN_A))
    g.upsert_pool_edges(edges)
    return pend.to_opportunity(chain_id=1, block_number=100, graph=g)


def _validator_fixture(*, profit=750_000, amount_in=2_500_000, quote_raises=None):
    captured = {"yieldOut_calls": [], "estimate_gas_calls": 0, "eth_call_calls": 0,
                "swap_calls": []}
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
            captured["swap_calls"].append((ad, force_balancer, tip, valid_until))
            class Pending:
                def build_transaction(self, kwargs):
                    return {"from": kwargs.get("from"), "data": "0xdeadbeef"}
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


class TestRealMempoolRouteEvidence(unittest.TestCase):
    """T2: a REAL PendingOpportunity.to_opportunity() candidate carries the
    normalized fee array into validation AND adversarial simulation."""

    def test_to_opportunity_normalizes_fees_once(self):
        opp = _real_mempool_pending(fees_bps=(30, 30))
        self.assertEqual(opp.metadata["route_fee_evidence"], "ok")
        self.assertEqual(opp.metadata["fees_bps"], [30, 30])
        self.assertEqual(opp.metadata["fees_pip"], [3000, 3000])
        self.assertEqual(route_fees_pip(opp), [3000, 3000])

    def test_validation_quotes_with_the_normalized_fee_array(self):
        opp = _real_mempool_pending()
        validator, captured = _validator_fixture()
        with patch("validation.opportunity.select_lender",
                   return_value=SimpleNamespace(mode=1)), \
             patch("validation.opportunity.recorded_agent_address", return_value=FAKE_AGENT):
            result = validator.validate(opp, block_number=100)
        self.assertTrue(result.ok)
        raw = captured["yieldOut_calls"][0]
        self.assertEqual(len(raw[4]), 2)           # fee-array LENGTH matches the route
        self.assertEqual(raw[4], [3000, 3000])     # and the VALUES are the route's pips

    def test_adversarial_uses_the_same_array(self):
        opp = _real_mempool_pending()
        opp.metadata.update({
            "validated_lender_mode": 1,
            "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1,
            "validated_profit_floor_wei": 700_000,
            "competition_level": "low",
        })
        from validation.adversarial import AdversarialSimulator
        sim = AdversarialSimulator.__new__(AdversarialSimulator)
        sim.w3 = MagicMock()
        sim.w3.to_checksum_address = lambda v: v
        sim.chain_id = ETHEREUM
        sim.address = FAKE_ARB
        contract = MagicMock()
        contract.functions.swap.return_value.build_transaction.return_value = {}
        contract.functions.yieldOut = MagicMock(
            side_effect=AssertionError("no re-quote (R1-C)"))
        sim.contract = contract
        tx = sim._build_candidate_tx(opp, FAKE_AGENT, 100)
        args = contract.functions.swap.call_args.args
        raw = args[0]
        self.assertEqual(raw[4], [3000, 3000])     # SAME ordered fee array
        self.assertEqual(args[2], builder_tip_bps_for("low"))
        contract.functions.yieldOut.assert_not_called()


class TestMempoolAmountSelectionParity(unittest.TestCase):
    """T3: the adversarial candidate and the final mempool transaction share
    the SAME amount-selection policy — amountIn = 0, contract-computed
    optimal borrow — plus the same mode, route, fees and tip."""

    def test_candidate_and_final_tx_agree(self):
        opp = _real_mempool_pending()
        opp.competition_level = "medium"
        opp.metadata.update({
            "validated_lender_mode": 1,
            "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1,
            "validated_profit_floor_wei": 700_000,
            "competition_level": "medium",
        })
        # adversarial candidate
        from validation.adversarial import AdversarialSimulator
        sim = AdversarialSimulator.__new__(AdversarialSimulator)
        sim.w3 = MagicMock()
        sim.w3.to_checksum_address = lambda v: v
        sim.chain_id = ETHEREUM
        sim.address = FAKE_ARB
        contract = MagicMock()
        contract.functions.swap.return_value.build_transaction.return_value = {}
        sim.contract = contract
        sim._build_candidate_tx(opp, FAKE_AGENT, 100)
        (raw, force_balancer, tip, _valid) = contract.functions.swap.call_args.args
        # final executor construction (mempool: amount_in = 0)
        from executor.builder import build_arb_data
        arb_data = build_arb_data(
            ad_tuple=None,
            opp_tokens=list(opp.tokens),
            opp_pools=list(opp.pools),
            opp_fees_pip=route_fees_pip(opp),
            amount_in=0,
            token_in=opp.tokens[0],
            mode=1,
            min_profit=700_000,
        )
        self.assertEqual(raw[0], 0)                       # SAME policy: amountIn = 0
        self.assertEqual(arb_data["amountIn"], 0)
        self.assertEqual(raw[1], 700_000)                 # SAME validated floor
        self.assertEqual(arb_data["minProfit"], 700_000)
        self.assertEqual(raw[6], 1)                       # SAME mode
        self.assertEqual(arb_data["mode"], 1)
        self.assertFalse(force_balancer)
        self.assertEqual(list(raw[2]), [t.lower() for t in arb_data["tokens"]])
        self.assertEqual(list(raw[3]), [p.lower() for p in arb_data["pools"]])
        self.assertEqual(list(raw[4]), list(arb_data["fees"]))
        self.assertEqual(tip, builder_tip_bps_for("medium"))   # SAME policy tip


class TestV2FeeMismatchOnRealEvidence(unittest.TestCase):
    """T4: a V2 route whose ACTUAL fee evidence mismatches the contract's
    fixed 997/1000 math cannot pass the execution gate."""

    def test_real_mempool_25bps_v2_route_rejected_pre_quote(self):
        opp = _real_mempool_pending(fees_bps=(25, 25),
                                    protocols=("uniswap_v2", "uniswap_v2"))
        self.assertEqual(opp.metadata["fees_pip"], [2500, 2500])
        validator, captured = _validator_fixture()
        with patch("validation.opportunity.recorded_agent_address", return_value=FAKE_AGENT):
            result = validator.validate(opp, block_number=100)
        self.assertFalse(result.ok)
        self.assertIn("v2 fee mismatch", result.reason)
        self.assertFalse(result.quote_attempted)
        self.assertEqual(captured["yieldOut_calls"], [])

    def test_real_mempool_30bps_v2_route_reaches_the_quote(self):
        opp = _real_mempool_pending(fees_bps=(30, 30))
        validator, captured = _validator_fixture()
        with patch("validation.opportunity.select_lender",
                   return_value=SimpleNamespace(mode=1)), \
             patch("validation.opportunity.recorded_agent_address", return_value=FAKE_AGENT):
            result = validator.validate(opp, block_number=100)
        self.assertTrue(result.ok)
        self.assertEqual(len(captured["yieldOut_calls"]), 1)


# ══════════════════════════════════════════════════════════════════════════════
# T5 — R1-D: adversarial gas in economics
# ══════════════════════════════════════════════════════════════════════════════

def _econ_opp(extra=None):
    opp = Opportunity(
        opp_type=OppType.DEX_SPREAD, chain_id=ETHEREUM, arb_kind=ArbKind.CYCLE,
        block_number=100, tokens=[WETH, TOKEN_B, WETH], pools=[POOL_1, POOL_2],
        fees=[3000, 3000], dexes=["uniswap_v3", "uniswap_v3"],
        estimated_profit_usd=5.0, net_profit_usd=4.0, gas_cost_usd=0.5,
        competition_level="low", simulation_profit_wei=0,
        metadata={
            "validated_profit_floor_wei": 10 * W,
            "validated_gas_units": 300_000,
            "gas_price_wei": 2_000_000_000,
            "root_token": WETH,
            "validated_lender_mode": 1,
            "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1,
            **(extra or {}),
        },
    )
    return opp


def _enrich(opp):
    with patch("optimizer.opportunity_economics.token_price_evidence", return_value=_price_ev(3000.0)), \
         patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=18):
        return enrich(opp, native_price_usd=3000.0)


class TestAdversarialGasInEconomics(unittest.TestCase):
    """T5: the adversarial measurement of the ACTUAL mode is the economics
    gas input (not just the transaction gas limit)."""

    def test_adversarial_units_drive_the_cost(self):
        out = _enrich(_econ_opp({"adversarial_gas_units": 50_000}))
        econ = out.metadata["execution_economics"]
        self.assertEqual(econ["gas_units_source"], "adversarial_simulation")
        self.assertEqual(econ["gas_units"], 50_000)
        self.assertEqual(econ["gas_cost_native_wei"], 50_000 * 2_000_000_000)

    def test_validated_units_are_the_fallback(self):
        out = _enrich(_econ_opp())
        econ = out.metadata["execution_economics"]
        self.assertEqual(econ["gas_units_source"], "validated")
        self.assertEqual(econ["gas_units"], 300_000)


# ══════════════════════════════════════════════════════════════════════════════
# T6 — R1-D: validation build carries the actual tip
# ══════════════════════════════════════════════════════════════════════════════

class TestValidationUsesActualTip(unittest.TestCase):
    def test_stage2_build_carries_policy_tip_bps(self):
        opp = _real_mempool_pending()
        opp.competition_level = "high"
        opp.metadata["competition_level"] = "high"
        validator, captured = _validator_fixture()
        with patch("validation.opportunity.select_lender",
                   return_value=SimpleNamespace(mode=1)), \
             patch("validation.opportunity.recorded_agent_address", return_value=FAKE_AGENT):
            result = validator.validate(opp, block_number=100)
        self.assertTrue(result.ok)
        _, force_balancer, tip, _ = captured["swap_calls"][0]
        self.assertEqual(tip, builder_tip_bps_for("high"))   # 3000 — NOT a zero-tip estimate
        self.assertEqual(tip, 3000)


# ══════════════════════════════════════════════════════════════════════════════
# T7 — R1-D: final Flashbots gas evidence re-check
# ══════════════════════════════════════════════════════════════════════════════

ECON = {
    # gross 2e16 @ $3000/token, native $3000: at the validated 100k gas the
    # net is $29.4; at the measured 300k gas it is NEGATIVE — the sim-gas
    # delta crosses the configured $1 minimum.
    "gross_profit_token": 20_000_000_000_000_000,
    "gas_cost_token": 0, "flashloan_fee_token": 0, "protocol_cost_token": 0,
    "builder_tip_token": 0, "builder_tip_bps": 0, "builder_tip_paid_path": False,
    "execution_buffer_token": 0,
    "deterministic_net_token": 20_000_000_000_000_000,
    "gas_units": 100_000, "gas_units_source": "validated",
    "gas_price_wei": 102_000_000_000, "gas_price_basis": "expected_effective_eip1559",
    "gas_cost_native_wei": 0, "fee_model": "eip1559", "l1_data_fee_wei": 0,
    "l1_data_fee_source": "none_no_separate_l1_component",
    "native_price_usd": 3000.0, "native_price_source": "oracle",
    "profit_token_decimals": 18, "profit_token_price_usd": 3000.0,
    "net_profit_usd": 29.4,
}
ENVELOPE = {"base_fee_wei": 100_000_000_000, "priority_fee_wei": 2_000_000_000,
            "effective_gas_price_wei": 102_000_000_000, "max_fee_per_gas_wei": 122_000_000_000}


class _R1ExecutorHarness:
    def arm(self):
        self._original = CHAINS[SEPOLIA].arb_exec_address
        CHAINS[SEPOLIA].arb_exec_address = FAKE_ARB
        self._env = patch.dict(os.environ, {"EXECUTE_ONCHAIN": "true"})
        self._env.start()
        self.audit_patch = patch("executor.executor.execution_audit.record_execution", MagicMock())
        self.audit_patch.start()
        self.get_sender = patch("executor.executor.get_sender", return_value=FAKE_AGENT).start()
        self.build_tx = patch("executor.executor.build_execute_tx",
                              return_value={"to": FAKE_ARB, "value": 0, "data": "0xdeadbeef"}).start()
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
        CHAINS[SEPOLIA].arb_exec_address = self._original


class TestFlashbotsSimGasRecheck(unittest.TestCase, _R1ExecutorHarness):
    """T7: a candidate whose final exact-simulation gas moves canonical net
    below the configured minimum is NOT signed or submitted."""

    def setUp(self):
        self.arm()
        self.addCleanup(self.disarm)

    def _mempool_opp(self):
        opp = Opportunity(
            opp_type=OppType.DEX_SPREAD, chain_id=SEPOLIA, arb_kind=ArbKind.BACKRUN,
            block_number=100, tokens=[TOKEN_A, TOKEN_B, TOKEN_A], pools=[POOL_1, POOL_2],
            fees=[3000, 3000], dexes=["uniswap_v2", "uniswap_v2"],
            estimated_profit_usd=50.0, net_profit_usd=50.0, gas_cost_usd=1.0,
            competition_level="low", simulation_profit_wei=0,
            metadata={
                "is_mempool": True, "trigger_tx": "", "execution_simulated": True,
                "execution_ready": True, "execution_supported": True,
                "validated_profit_floor_wei": 20_000_000_000_000_000,
                "validated_gas_units": 100_000, "validated_lender_mode": 1, "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1, "quote_returned": True, "fees_pip": [3000, 3000],
            "validation_block": 100,
            "validation_block_hash": "0x" + "ab" * 32, "quote_returned": True,
                "gas_price_wei": 102_000_000_000,
                "gas_fee_envelope": dict(ENVELOPE),
                "execution_economics": dict(ECON),
                "economics_profitable": True, "root_token": TOKEN_A,
            },
        )
        return opp

    def test_heavier_sim_gas_refuses_submission(self):
        """The exact-tx simulation measured 300k gas (3× the validated
        estimate) — canonical net drops below the $1 minimum: no signature,
        no submission."""
        opp = self._mempool_opp()
        self.executor.use_flashbots = True
        with patch.object(self.executor, "execution_simulation",
                          return_value={"success": True, "gas_used": 300_000}):
            result = self.executor.submit(opp)
        self.assertIsNone(result)
        self.sign.assert_not_called()
        self.relay.assert_not_called()

    def test_matching_sim_gas_still_submits(self):
        """The same candidate with simulation gas EQUAL to the approved
        estimate passes the re-check and is submitted (distinct behaviour
        proves the re-check, not the fixture, decides)."""
        opp = self._mempool_opp()
        self.executor.use_flashbots = True
        with patch.object(self.executor, "execution_simulation",
                          return_value={"success": True, "gas_used": 100_000}):
            result = self.executor.submit(opp)
        self.assertIsNotNone(result)
        self.assertEqual(result.outcome, "submitted")


# ══════════════════════════════════════════════════════════════════════════════
# T8/T9/T15 — R1-E: chain-specific fee accounting
# ══════════════════════════════════════════════════════════════════════════════

def _done_receipt(status=1, gas_used=300_000, eff_price=2_000_000_000,
                  token=None, amt=2 * W):
    from config import get_chain
    token = token or get_chain(SEPOLIA).wrapped_native
    receipt = {"status": status, "gasUsed": gas_used,
               "effectiveGasPrice": eff_price, "logs": []}
    done = [SimpleNamespace(args=SimpleNamespace(token=token, amt=amt))]
    return receipt, done


class TestBaseL1FeeAccounting(unittest.TestCase, _R1ExecutorHarness):
    """T8: on OP Stack chains the L1 data fee is included ONCE in preflight
    economics and ONCE in confirmation accounting (receipt covers L2 only)."""

    def setUp(self):
        self.arm()

    def test_preflight_l1_included_once(self):
        """enrich on a Base candidate adds the stamped GasPriceOracle fee to
        the native gas cost exactly once."""
        opp = Opportunity(
            opp_type=OppType.DEX_SPREAD, chain_id=BASE, arb_kind=ArbKind.CYCLE,
            block_number=100, tokens=[WETH, TOKEN_B, WETH], pools=[POOL_1, POOL_2],
            fees=[3000, 3000], dexes=["uniswap_v2", "uniswap_v2"],
            competition_level="low", simulation_profit_wei=0,
            metadata={
                "validated_profit_floor_wei": 10 * W,
                "adversarial_gas_units": 300_000,
                "gas_price_wei": 2_000_000_000,
                "l1_data_fee_wei": 42_000_000_000_000,   # oracle evidence (wei)
                "root_token": WETH,
                "validated_lender_mode": 1,
            "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1,
            },
        )
        with patch("optimizer.opportunity_economics.token_price_evidence", return_value=_price_ev(3000.0)), \
             patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=18):
            out = enrich(opp)
        econ = out.metadata["execution_economics"]
        self.assertEqual(econ["fee_model"], "opstack_l1_data_fee")
        # gas_native = units × price + L1 — the L1 component appears EXACTLY ONCE
        self.assertEqual(econ["gas_cost_native_wei"],
                         300_000 * 2_000_000_000 + 42_000_000_000_000)
        self.assertEqual(econ["l1_data_fee_wei"], 42_000_000_000_000)

    def test_missing_l1_evidence_is_unresolved_on_base(self):
        opp = Opportunity(
            opp_type=OppType.DEX_SPREAD, chain_id=BASE, arb_kind=ArbKind.CYCLE,
            block_number=100, tokens=[WETH, TOKEN_B, WETH], pools=[POOL_1, POOL_2],
            fees=[3000, 3000], dexes=["uniswap_v2", "uniswap_v2"],
            competition_level="low", simulation_profit_wei=0,
            metadata={
                "validated_profit_floor_wei": 10 * W,
                "validated_gas_units": 300_000,
                "gas_price_wei": 2_000_000_000,
                "root_token": WETH,
                "validated_lender_mode": 1,
            "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1,
                # NO l1_data_fee_wei and NO unresolved flag → engine never
                # established the complete fee → economics unresolved
            },
        )
        with patch("optimizer.opportunity_economics.token_price_evidence", return_value=_price_ev(3000.0)), \
             patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=18):
            out = enrich(opp)
        self.assertEqual(out.metadata["economics_status"], "unresolved")
        self.assertIn("L1 data-availability fee", out.metadata["economics_unresolved_reason"])

    def test_confirmation_l1_added_once_over_the_signed_payload(self):
        """The receipt's gasUsed × effectiveGasPrice covers L2 execution ONLY
        on Base; the L1 fee comes from the oracle over the ACTUAL signed
        payload — queried exactly once."""
        from config import get_chain
        self._base_addr = CHAINS[BASE].arb_exec_address
        CHAINS[BASE].arb_exec_address = FAKE_ARB
        self.addCleanup(setattr, CHAINS[BASE], "arb_exec_address", self._base_addr)
        self.executor = ArbExecutor(MagicMock(), chain_id=BASE)
        receipt, done = _done_receipt(token=get_chain(BASE).wrapped_native)
        processor = MagicMock(return_value=done)
        self.executor._arb_exec.events.DONE.return_value.process_receipt = processor
        with patch("executor.executor.op_stack_l1_data_fee",
                   return_value=42_000_000_000_000) as oracle:
            evidence = self.executor.extract_done_evidence(
                receipt, 1000, raw_signed_tx=b"\x01\x02\x03signed")
        self.assertEqual(oracle.call_count, 1)
        self.assertEqual(evidence["l2_gas_expenditure_native_wei"], 300_000 * 2_000_000_000)
        self.assertEqual(evidence["l1_data_fee_native_wei"], 42_000_000_000_000)
        self.assertEqual(evidence["gas_expenditure_native_wei"],
                         300_000 * 2_000_000_000 + 42_000_000_000_000)
        self.assertEqual(evidence["owner_net_pnl_token_wei"], 2 * W - 2 * W // 10)
        self.assertEqual(evidence["builder_tip_wei"], 2 * W // 10)


class TestArbitrumNoDoubleCount(unittest.TestCase):
    """T9: on Arbitrum the estimate/receipt already include the L1 component
    — the decomposition is evidence only and is NEVER added a second time."""

    def test_economics_add_no_l1_component(self):
        opp = Opportunity(
            opp_type=OppType.DEX_SPREAD, chain_id=ARBITRUM, arb_kind=ArbKind.CYCLE,
            block_number=100, tokens=[WETH, TOKEN_B, WETH], pools=[POOL_1, POOL_2],
            fees=[3000, 3000], dexes=["uniswap_v2", "uniswap_v2"],
            competition_level="low", simulation_profit_wei=0,
            metadata={
                "validated_profit_floor_wei": 10 * W,
                "validated_gas_units": 300_000,
                "gas_price_wei": 2_000_000_000,
                "root_token": WETH,
                "validated_lender_mode": 1,
            "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1,
                # deliberately NO l1_data_fee_wei — the model must not need it
            },
        )
        with patch("optimizer.opportunity_economics.token_price_evidence", return_value=_price_ev(3000.0)), \
             patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=18):
            out = enrich(opp)
        econ = out.metadata["execution_economics"]
        self.assertEqual(econ["fee_model"], "arbitrum_l1_included")
        self.assertEqual(econ["l1_data_fee_wei"], 0)
        self.assertEqual(econ["gas_cost_native_wei"], 300_000 * 2_000_000_000)
        self.assertEqual(out.metadata["economics_status"], "resolved")

    def test_nodeinterface_components_are_evidence_not_adders(self):
        from executor.builder import estimate_l1_data_fee, arbitrum_l1_fee_components, FEE_MODEL_ARBITRUM
        w3 = MagicMock()
        node = w3.eth.contract.return_value
        node.functions.gasEstimateComponents.return_value.call.return_value = (
            500_000, 60_000, 30_000_000_000, 200_000)
        comps = arbitrum_l1_fee_components(w3, FAKE_ARB, b"\x01")
        self.assertEqual(comps["l1_component_wei"], 60_000 * (30_000_000_000 + 200_000))
        # the model-aware helper NEVER returns an adder for Arbitrum
        self.assertEqual(estimate_l1_data_fee(w3, ARBITRUM, b"\x01"), 0)
        self.assertEqual(estimate_l1_data_fee(w3, ARBITRUM, b""), 0)

    def test_receipt_accounting_is_complete_without_an_l1_add(self):
        harness = _R1ExecutorHarness()
        harness.arm()
        self.addCleanup(harness.disarm)
        self._arb_addr = CHAINS[ARBITRUM].arb_exec_address
        CHAINS[ARBITRUM].arb_exec_address = FAKE_ARB
        self.addCleanup(setattr, CHAINS[ARBITRUM], "arb_exec_address", self._arb_addr)
        executor = ArbExecutor(MagicMock(), chain_id=ARBITRUM)
        receipt, done = _done_receipt()
        processor = MagicMock(return_value=done)
        executor._arb_exec.events.DONE.return_value.process_receipt = processor
        with patch("executor.executor.op_stack_l1_data_fee") as oracle:
            evidence = executor.extract_done_evidence(receipt, 1000, raw_signed_tx=b"\x01")
        oracle.assert_not_called()   # the L1 oracle is never consulted on Arbitrum
        self.assertEqual(evidence["gas_expenditure_native_wei"],
                         300_000 * 2_000_000_000)   # receipt gasUsed is already complete


# ══════════════════════════════════════════════════════════════════════════════
# T10/T11/T12 — R1-F: shared envelope, chain caps, break-even budget
# ══════════════════════════════════════════════════════════════════════════════

def _build_w3(*, base_fee=int(200e9), chain_id=ETHEREUM):
    w3 = MagicMock()
    w3.eth.get_block.return_value = {"baseFeePerGas": base_fee, "number": 100}
    type(w3.eth).max_priority_fee = property(lambda _: 2_000_000_000)
    w3.eth.chain_id = chain_id
    w3.eth.block_number = 100
    w3.eth.get_transaction_count.return_value = 1
    w3.to_checksum_address = lambda v: v
    return w3


class TestSharedEnvelopeConstruction(unittest.TestCase, _R1ExecutorHarness):
    """T10: builder and economics use the SAME carried fee envelope —
    construction does NOT re-read the chain."""
    def setUp(self):
        self.arm()
        # policy-valid chain for the carried basis (Ethereum 750 gwei cap)
        self._chain_addr = CHAINS[ETHEREUM].arb_exec_address
        CHAINS[ETHEREUM].arb_exec_address = FAKE_ARB
        self.addCleanup(setattr, CHAINS[ETHEREUM], "arb_exec_address", self._chain_addr)

    def test_build_uses_the_carried_envelope_verbatim(self):
        w3 = _build_w3(base_fee=int(900e9))   # chain says 900 gwei NOW
        carried = SimpleNamespace(base_fee_wei=30_000_000_000, priority_fee_wei=2_000_000_000,
                                  effective_gas_price_wei=32_000_000_000,
                                  max_fee_per_gas_wei=40_000_000_000)
        arb_exec = MagicMock()
        arb_exec.functions.swap.return_value.build_transaction.side_effect = (
            lambda kw: {"to": FAKE_ARB, "value": 0, "chainId": ETHEREUM,
                        "gas": kw["gas"], "maxFeePerGas": kw["maxFeePerGas"],
                        "maxPriorityFeePerGas": kw["maxPriorityFeePerGas"],
                        "data": "0x"})
        tx = build_execute_tx(
            w3=w3, arb_exec=arb_exec,
            arb_data={"amountIn": 0, "minProfit": 1, "tokens": [], "pools": [],
                      "fees": [], "tokenIn": TOKEN_A, "mode": 1},
            force_balancer=False, builder_tip_bps=1000, sender=FAKE_AGENT,
            gas_units=500_000, fee_envelope=carried,
        )
        # the CARRIED basis wins — no fresh (higher) price was substituted
        self.assertEqual(tx["maxFeePerGas"], 40_000_000_000)
        self.assertEqual(tx["maxPriorityFeePerGas"], 2_000_000_000)
        arb_exec.functions.swap.assert_called_once()

    def test_fresh_envelope_above_approval_is_refused_pre_sign(self):
        """Without a carried envelope the executor resolves a fresh basis; a
        HIGHER effective price than the approved one is a refusal, never a
        silent re-approval (R1 §R1-F)."""
        opp = Opportunity(
            opp_type=OppType.DEX_SPREAD, chain_id=SEPOLIA, arb_kind=ArbKind.BACKRUN,
            block_number=100, tokens=[TOKEN_A, TOKEN_B, TOKEN_A], pools=[POOL_1, POOL_2],
            fees=[3000, 3000], dexes=["uniswap_v2", "uniswap_v2"],
            estimated_profit_usd=50.0, net_profit_usd=50.0, gas_cost_usd=1.0,
            competition_level="low", simulation_profit_wei=0,
            metadata={
                "is_mempool": True, "trigger_tx": "", "execution_simulated": True,
                "execution_ready": True, "execution_supported": True,
                "validated_profit_floor_wei": 50_600_000_000_000_000_000,
                "validated_gas_units": 100_000, "validated_lender_mode": 1, "quote_amount_in_raw": 2_500_000, "quote_amount_in_mode": 1, "quote_returned": True, "fees_pip": [3000, 3000],
                # NO carried envelope; approval price was 102 gwei
                "gas_price_wei": 102_000_000_000,
                "execution_economics": dict(ECON),
                "economics_profitable": True, "root_token": TOKEN_A,
            },
        )
        # fresh envelope resolves 302 gwei effective (base 300 + prio 2) — ABOVE approval
        with patch("executor.executor.estimate_fee_envelope",
                   return_value=SimpleNamespace(base_fee_wei=300_000_000_000,
                                                priority_fee_wei=2_000_000_000,
                                                effective_gas_price_wei=302_000_000_000,
                                                max_fee_per_gas_wei=362_000_000_000)):
            result = self.executor.submit(opp)
        self.assertIsNone(result)              # refused at the pre-sign re-check
        self.sign.assert_not_called()
        self.relay.assert_not_called()


class TestPriorityFallbackCaps(unittest.TestCase):
    """T11: the 2-gwei fallback is clamped to the chain's reviewed ceiling."""

    def test_base_cap_clamps_the_fallback(self):
        w3 = _build_w3()
        w3.eth.chain_id = BASE
        type(w3.eth).max_priority_fee = property(
            lambda _: (_ for _ in ()).throw(RuntimeError("no prio")))
        env = estimate_fee_envelope(w3)
        self.assertIsNotNone(env)
        # Base policy ceiling is 1 gwei → the fallback is clamped to 1 gwei
        self.assertEqual(env.priority_fee_wei, 1_000_000_000)
        self.assertEqual(env.effective_gas_price_wei, int(200e9) + 1_000_000_000)

    def test_ethereum_fallback_stays_at_the_floor(self):
        w3 = _build_w3()
        type(w3.eth).max_priority_fee = property(
            lambda _: (_ for _ in ()).throw(RuntimeError("no prio")))
        env = estimate_fee_envelope(w3)
        self.assertEqual(env.priority_fee_wei, 2_000_000_000)   # 2 gwei floor ≤ 30 gwei cap

    def test_policyless_chain_fails_closed(self):
        w3 = _build_w3()
        w3.eth.chain_id = 999999999
        self.assertIsNone(estimate_fee_envelope(w3))


class TestBreakEvenBudget(unittest.TestCase):
    """T12: the signed envelope cannot spend more than the opportunity's
    remaining profit budget under the permitted gas limit."""

    ARB_DATA = {"amountIn": 0, "minProfit": 1, "tokens": [], "pools": [],
                "fees": [], "tokenIn": TOKEN_A, "mode": 1}

    def _build(self, budget, gas=1_500_000, l1=0):
        w3 = _build_w3()
        arb_exec = MagicMock()
        arb_exec.functions.swap.return_value.build_transaction.side_effect = lambda kw: {
            "to": FAKE_ARB, "value": 0, "chainId": ETHEREUM,
            "gas": kw["gas"], "maxFeePerGas": kw["maxFeePerGas"],
            "maxPriorityFeePerGas": kw["maxPriorityFeePerGas"], "data": "0x"}
        self._chain_addr = CHAINS[ETHEREUM].arb_exec_address
        CHAINS[ETHEREUM].arb_exec_address = FAKE_ARB
        self.addCleanup(setattr, CHAINS[ETHEREUM], "arb_exec_address", self._chain_addr)
        return build_execute_tx(
            w3=w3, arb_exec=arb_exec, arb_data=dict(self.ARB_DATA),
            force_balancer=False, builder_tip_bps=1000, sender=FAKE_AGENT,
            gas_units=gas,
            fee_envelope=SimpleNamespace(base_fee_wei=100_000_000_000,
                                         priority_fee_wei=2_000_000_000,
                                         effective_gas_price_wei=102_000_000_000,
                                         max_fee_per_gas_wei=122_000_000_000),
            fee_budget_wei=budget, l1_data_fee_wei=l1,
        )

    def test_budget_clamps_max_fee(self):
        # budget 165e15 wei / 1.5e6 gas → 110 gwei affordable ceiling: above
        # the 102 gwei EXPECTED price, below the 122 gwei worst-case ceiling
        tx = self._build(165_000_000_000_000_000)
        self.assertEqual(tx["maxFeePerGas"], 110_000_000_000)
        self.assertGreaterEqual(tx["maxFeePerGas"], 102_000_000_000)

    def test_budget_impossible_basis_refused(self):
        # budget 150e15 / 1.5e6 gas → 100 gwei < the 102 gwei EXPECTED price
        from executor.errors import ExecutionRefused
        with self.assertRaises(ExecutionRefused):
            self._build(150_000_000_000_000_000)

    def test_l1_fee_counts_inside_the_budget(self):
        # the reserved L1 data fee consumes part of the SAME budget first
        budget = 177_000_000_000_000_000
        l1 = 12_000_000_000_000_000    # leaves 165e15 for gas → 110 gwei clamp
        tx = self._build(budget, gas=1_500_000, l1=l1)
        self.assertEqual(tx["maxFeePerGas"], (budget - l1) // 1_500_000)


# ══════════════════════════════════════════════════════════════════════════════
# T13/T14 — R1-G: current native valuation, zero-decimal evidence
# ══════════════════════════════════════════════════════════════════════════════

class TestCurrentNativeValuation(unittest.TestCase):
    """T13: the production enrich resolves the CURRENT oracle price for the
    chain's wrapped-native asset — no static default."""

    def test_oracle_native_price_is_used(self):
        opp = _econ_opp()
        with patch("optimizer.opportunity_economics.token_price_evidence",
                   return_value=_price_ev(3000.0)), \
             patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=18):
            out = enrich(opp)          # NO explicit native price — production path
        econ = out.metadata["execution_economics"]
        # provenance: the oracle SOURCE and TIMESTAMP are stamped on the record
        self.assertEqual(econ["native_price_source"], "oracle:binance")
        self.assertIsNotNone(econ["native_price_timestamp"])
        self.assertEqual(econ["profit_token_price_source"], "binance")
        self.assertEqual(econ["native_price_usd"], 3000.0)
        # gas conversion used the CURRENT oracle native price
        self.assertEqual(econ["gas_cost_native_wei"], 300_000 * 2_000_000_000)

    def test_unavailable_native_price_is_unresolved(self):
        opp = _econ_opp({"root_token": TOKEN_A})
        with patch("optimizer.opportunity_economics.token_price_evidence",
                   side_effect=lambda addr: {"price_usd": 1000.0, "source": "binance",
                                             "timestamp": time.time(), "age_seconds": 0.0}
                   if addr.lower() != WETH.lower() else None), \
             patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=18):
            out = enrich(opp)
        self.assertEqual(out.metadata["economics_status"], "unresolved")
        self.assertIn("current native-token price unavailable", out.metadata["economics_unresolved_reason"])


class TestZeroDecimalEvidence(unittest.TestCase):
    """T14: a KNOWN zero-decimal token is legitimate evidence, not unknown."""

    def test_zero_decimals_accepted(self):
        opp = _econ_opp({"root_token": TOKEN_A})
        opp.metadata["validated_profit_floor_wei"] = 10 * W
        with patch("optimizer.opportunity_economics.token_price_evidence", return_value=_price_ev(1.0)), \
             patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=0):
            out = enrich(opp)
        self.assertEqual(out.metadata["economics_status"], "resolved")
        self.assertEqual(out.metadata["execution_economics"]["profit_token_decimals"], 0)

    def test_absent_decimals_still_fail_closed(self):
        opp = _econ_opp({"root_token": TOKEN_A})
        with patch("optimizer.opportunity_economics.token_price_evidence", return_value=_price_ev(1.0)), \
             patch("optimizer.opportunity_economics.token_decimals_or_none", return_value=None):
            out = enrich(opp)
        self.assertEqual(out.metadata["economics_status"], "unresolved")
        self.assertIn("decimals unknown", out.metadata["economics_unresolved_reason"])


# ══════════════════════════════════════════════════════════════════════════════
# T15 — R1-E: confirmed PnL reconciliation
# ══════════════════════════════════════════════════════════════════════════════

class TestConfirmedPnlReconciliation(unittest.TestCase, _R1ExecutorHarness):
    """T15: confirmed results reconcile the operator's received token profit
    (gross − builder tip) against the TOTAL actual native fee expenditure
    (L2 gas + L1 data fee where the chain charges it separately)."""

    def test_full_reconciliation_on_base(self):
        from config import get_chain
        self._base_addr = CHAINS[BASE].arb_exec_address
        CHAINS[BASE].arb_exec_address = FAKE_ARB
        self.addCleanup(setattr, CHAINS[BASE], "arb_exec_address", self._base_addr)
        executor = ArbExecutor(MagicMock(), chain_id=BASE)
        receipt, done = _done_receipt(token=get_chain(BASE).wrapped_native, gas_used=400_000,
                                      eff_price=1_000_000_000, amt=2 * W)
        executor._arb_exec.events.DONE.return_value.process_receipt = MagicMock(return_value=done)
        with patch("executor.executor.op_stack_l1_data_fee",
                   return_value=15_000_000_000_000):
            evidence = executor.extract_done_evidence(
                receipt, 2000, raw_signed_tx=b"payload")
        self.assertEqual(evidence["gross_amt"], 2 * W)
        self.assertEqual(evidence["builder_tip_wei"], 2 * W * 2000 // 10_000)
        self.assertEqual(evidence["owner_net_pnl_token_wei"],
                         2 * W - 2 * W * 2000 // 10_000)
        self.assertEqual(evidence["l2_gas_expenditure_native_wei"], 400_000 * 1_000_000_000)
        self.assertEqual(evidence["l1_data_fee_native_wei"], 15_000_000_000_000)
        self.assertEqual(evidence["gas_expenditure_native_wei"],
                         400_000 * 1_000_000_000 + 15_000_000_000_000)


if __name__ == "__main__":
    unittest.main()
