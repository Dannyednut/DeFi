"""DSS-WO-ENG-019 §C — definitive `no arb` contract revert (offline, focused).

The ArbExec contract reverts with the exact reason ``no arb`` when a cycle
yields nothing. ``BaseDetector.simulate_cycle()`` must treat that revert as a
DEFINITIVE negative simulation result — returning the existing no-profit
result WITHOUT invoking the Python slippage fallback — while every other
revert reason or RPC error keeps the existing fallback behavior. The public
``simulate_cycle()`` return shape ``(ad_tuple, profit_raw, via_contract)`` is
unchanged; the distinction reaches downstream through ``via_contract=True``
with ``ad_tuple=None`` on the recognized path, and the downstream debug log
must not claim the Python fallback ran there.

All tests are deterministic and offline: the eth_call is a MagicMock, no
RPC endpoint is contacted.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from detectors.base import (
    BaseDetector, NoArbRevert, _is_no_arb_revert,
    NO_ARB_REVERT_REASON, _ERROR_STRING_SELECTOR,
)
from graph import ArbitrageCycle

TOKEN = "0x" + "aa" * 20
P1 = "0x" + "bb" * 20
P2 = "0x" + "cc" * 20

# Error(string) revert data encoding the reason "no arb":
# selector 0x08c379a0 | offset 0x20 | length 6 | padded utf-8 "no arb"
NO_ARB_PAYLOAD = (
    "0x08c379a0"
    "0000000000000000000000000000000000000000000000000000000000000020"
    "0000000000000000000000000000000000000000000000000000000000000006"
    "6e6f206172620000000000000000000000000000000000000000000000000000"
)
OTHER_PAYLOAD = NO_ARB_PAYLOAD.replace("66e6f20617262", "11111111111111", 1)


class DummyDetector(BaseDetector):
    name = "dummy"

    def on_block(self, block_number):
        pass


def _cycle() -> ArbitrageCycle:
    return ArbitrageCycle(
        tokens=[TOKEN, TOKEN, TOKEN],
        pools=[P1, P2],
        dexes=["V2", "V2"],
        fees=[30, 30],
        versions=[2, 2],
        log_weight_sum=0.0,
        estimated_profit_ratio=0.01,
        hop_count=2,
    )


def _detector(call_behavior) -> DummyDetector:
    d = DummyDetector(MagicMock(), MagicMock(), MagicMock(), MagicMock(), chain_id=1)
    d.graph.get_edge_by_pool_and_tokens = MagicMock(
        return_value=SimpleNamespace(protocol="uniswap_v2"))  # supported route
    d._arb_exec = MagicMock()
    d._arb_exec.functions.yieldOut.return_value.call.side_effect = call_behavior
    return d


# ── recognizer: exact representations ────────────────────────────────────────

def test_1_observed_message_form_is_recognized():
    """The observed Web3/RPC representation 'execution reverted: no arb'."""
    assert _is_no_arb_revert(ValueError("execution reverted: no arb"))
    assert _is_no_arb_revert(ValueError("no arb"))          # bare reason
    assert NO_ARB_REVERT_REASON == "no arb"


def test_2_encoded_error_string_payload_is_recognized():
    """The Error(string) selector 0x08c379a0 encoding 'no arb' is recognized,
    embedded in a message or carried on the exception's data attribute."""
    from detectors.base import _decode_error_string_payload
    assert _decode_error_string_payload(NO_ARB_PAYLOAD) == "no arb"
    assert _is_no_arb_revert(ValueError("execution reverted: " + NO_ARB_PAYLOAD))
    exc = ValueError("execution reverted")
    exc.data = NO_ARB_PAYLOAD                               # web3 ContractLogicError style
    assert _is_no_arb_revert(exc)
    exc2 = ValueError("execution reverted")
    exc2.data = {"message": "execution reverted: " + NO_ARB_PAYLOAD}
    assert _is_no_arb_revert(exc2)


def test_3_different_revert_reasons_are_not_misclassified():
    """Only the EXACT reason is recognized — other reverts and RPC errors
    keep the fallback behavior."""
    assert not _is_no_arb_revert(ValueError("execution reverted: insufficient liquidity"))
    assert not _is_no_arb_revert(ValueError("execution reverted: no arbitrary limit"))
    assert not _is_no_arb_revert(ValueError("connection timeout"))
    assert not _is_no_arb_revert(ValueError("no arguments supplied"))
    # corrupted payload (a different encoded reason) is not 'no arb'
    assert not _is_no_arb_revert(ValueError("execution reverted: " + OTHER_PAYLOAD))


# ── simulate_cycle: definitive negative without fallback ─────────────────────

def test_4_no_arb_revert_returns_no_profit_without_python_fallback():
    """The recognized `no arb` revert produces the existing no-profit result
    (None, 0, True) — the Python slippage fallback is NEVER invoked."""
    d = _detector(ValueError("execution reverted: no arb"))
    with patch.object(d, "_simulate_slippage_profit") as fallback:
        ad, profit, via_contract = d.simulate_cycle(_cycle(), 10 ** 18)
    assert (ad, profit, via_contract) == (None, 0, True)
    fallback.assert_not_called()


def test_5_encoded_no_arb_payload_skips_fallback_too():
    d = _detector(ValueError("execution reverted: " + NO_ARB_PAYLOAD))
    with patch.object(d, "_simulate_slippage_profit") as fallback:
        result = d.simulate_cycle(_cycle(), 10 ** 18)
    assert result == (None, 0, True)
    fallback.assert_not_called()


def test_6_other_revert_keeps_the_existing_fallback_behavior():
    """A different revert reason is NOT definitive: the Python fallback runs
    exactly as before and the return shape is unchanged."""
    d = _detector(ValueError("execution reverted: insufficient liquidity"))
    with patch.object(d, "_simulate_slippage_profit", return_value=0) as fallback:
        result = d.simulate_cycle(_cycle(), 10 ** 18)
    assert result == (None, 0, False)
    fallback.assert_called_once()


def test_7_generic_rpc_failure_keeps_the_existing_fallback_behavior():
    d = _detector(RuntimeError("connection timeout"))
    with patch.object(d, "_simulate_slippage_profit", return_value=250) as fallback:
        result = d.simulate_cycle(_cycle(), 10 ** 18)
    assert result == (None, 250, False)                    # fallback profit flows through
    fallback.assert_called_once()


def test_8_positive_contract_simulation_remains_unchanged():
    """A successful positive contract quote still returns the full ArbData
    tuple with via_contract=True and no fallback involvement."""
    ad = (10 ** 18, 0, [TOKEN], [P1, P2], [3000, 3000], TOKEN, 0)
    d = _detector(None)
    d._arb_exec.functions.yieldOut.return_value.call.side_effect = None
    d._arb_exec.functions.yieldOut.return_value.call.return_value = (ad, 12345)
    with patch.object(d, "_simulate_slippage_profit") as fallback:
        result = d.simulate_cycle(_cycle(), 10 ** 18)
    assert result == (ad, 12345, True)
    fallback.assert_not_called()


def test_9_contract_helper_raises_only_for_no_arb():
    """The minimal distinction lives between the helper and simulate_cycle():
    NoArbRevert for the exact reason, (None, 0) for everything else."""
    d = _detector(ValueError("execution reverted: no arb"))
    with pytest.raises(NoArbRevert):
        d._simulate_via_contract(_cycle(), 0)
    d2 = _detector(ValueError("execution reverted: insufficient liquidity"))
    assert d2._simulate_via_contract(_cycle(), 0) == (None, 0)


# ── downstream debug logging honesty ─────────────────────────────────────────

def test_10_downstream_debug_log_does_not_claim_fallback_ran():
    """Driving the REAL simulate_and_build on the recognized no-arb path:
    the debug log reports the definitive contract no-arb answer and does NOT
    claim that Python fallback simulation ran."""
    import detectors.cycles as cycles_mod

    det = cycles_mod.CycleDetector(
        MagicMock(), MagicMock(), MagicMock(), MagicMock(), chain_id=1)
    det.graph.get_edge_by_pool_and_tokens = MagicMock(
        return_value=SimpleNamespace(protocol="uniswap_v2"))
    det._arb_exec = MagicMock()
    det._arb_exec.functions.yieldOut.return_value.call.side_effect = \
        ValueError("execution reverted: no arb")

    cyc = _cycle()
    with patch.object(cycles_mod, "multicall3_batch_yieldOut", return_value={}), \
         patch.object(cycles_mod, "token_decimals", return_value=18), \
         patch.object(cycles_mod, "profit_in_best_unit", return_value=(0.0, "USD")), \
         patch.object(ArbitrageCycle, "rotate_to_best_start", lambda self, graph: self), \
         patch.object(cycles_mod, "log") as log_mock:
        opps = det.simulate_and_build([cyc], block_number=101, gas_usd=None, gas_wei=0)
        assert opps == []                       # definitive negative → no candidate
        debug_msgs = [c.args[0] for c in log_mock.debug.call_args_list]
        arb_msgs = [m for m in debug_msgs if "no-arb" in m or "fallback" in m]
        assert any("definitive no-arb" in m and "no Python fallback" in m
                   for m in arb_msgs)
        assert not any("simulation fallback" in m for m in arb_msgs)

    # and on a NON-no-arb failure the fallback claim stays honest (it did run)
    det2 = cycles_mod.CycleDetector(
        MagicMock(), MagicMock(), MagicMock(), MagicMock(), chain_id=1)
    det2.graph.get_edge_by_pool_and_tokens = MagicMock(
        return_value=SimpleNamespace(protocol="uniswap_v2"))
    det2._arb_exec = MagicMock()
    det2._arb_exec.functions.yieldOut.return_value.call.side_effect = \
        ValueError("connection timeout")
    with patch.object(det2, "_simulate_slippage_profit", return_value=0), \
         patch.object(cycles_mod, "multicall3_batch_yieldOut", return_value={}), \
         patch.object(cycles_mod, "token_decimals", return_value=18), \
         patch.object(cycles_mod, "profit_in_best_unit", return_value=(0.0, "USD")), \
         patch.object(ArbitrageCycle, "rotate_to_best_start", lambda self, graph: self), \
         patch.object(cycles_mod, "log") as log_mock2:
        det2.simulate_and_build([_cycle()], block_number=101, gas_usd=None, gas_wei=0)
        debug_msgs2 = [c.args[0] for c in log_mock2.debug.call_args_list]
        fb_msgs = [m for m in debug_msgs2 if "fallback" in m]
        assert any("simulation fallback" in m for m in fb_msgs)
