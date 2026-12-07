"""Adversarial / target-transaction simulation for mempool opportunities.

This layer is deliberately separate from discovery. Reserve math can identify a
candidate, but a backrun is promoted only when the target transaction and the
candidate transaction can be replayed sequentially against the same state.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from config import ARB_EXEC_ABI, get_chain
from executor.signer import recorded_agent_address
from log import get_logger

log = get_logger("adversarial_validation")

@dataclass(frozen=True)
class AdversarialResult:
    ok: bool
    status: str
    reason: str = ""
    gas_estimate: int = 0
    simulated_profit_wei: int = 0
    backend: str = ""

class AdversarialSimulator:
    """Replay target tx then exact ArbExec tx when the node supports it."""

    def __init__(self, w3, chain_id: int):
        self.w3 = w3
        self.chain_id = int(chain_id)
        chain = get_chain(self.chain_id)
        self.address = chain.arb_exec_address
        self.contract = None
        if self.address:
            self.contract = w3.eth.contract(
                address=w3.to_checksum_address(self.address), abi=ARB_EXEC_ABI
            )

    @staticmethod
    def _hex(v: Any) -> Any:
        if isinstance(v, (bytes, bytearray)):
            return "0x" + bytes(v).hex()
        if hasattr(v, "hex") and not isinstance(v, str):
            try: return v.hex()
            except Exception: pass
        return v

    def _tx_call(self, tx: dict) -> dict:
        allowed = ("from", "to", "gas", "gasPrice", "maxFeePerGas",
                   "maxPriorityFeePerGas", "value", "data", "nonce", "type", "accessList")
        out = {}
        for k in allowed:
            if k in tx and tx[k] is not None:
                v = tx[k]
                if isinstance(v, int):
                    v = hex(v)
                else:
                    v = self._hex(v)
                out[k] = v
        return out

    def _build_candidate_tx(self, opp, sender: str, block_number: int) -> dict:
        """Build the candidate transaction from VALIDATED evidence.

        DSS-WO-ENG-018 WS-B: the lender mode is the mode the validator
        CONFIRMED (``validated_lender_mode``) — never a hardcoded Balancer
        mode 0. The adversarial simulation must model the ACTUAL candidate
        mode; silently simulating a different lender mode would "validate" a
        transaction that is never constructed.

        DSS-WO-ENG-018 WS-C: the builder tip is the SHARED policy tip
        (``builder_tip_bps_for``) — the same bps the final constructed
        transaction carries, so the simulation's economics match the real
        execution (Exec.sol pays the tip only on the WETH-profit path).

        DSS-WO-ENG-018 WS-A: no ``yieldOut`` re-quote — the validated profit
        floor and mode are REUSED from the validator. At the same enforced
        block a re-quote is a pure view call and would add one full EVM route
        execution and one RPC round-trip without adding any evidence.
        """
        if not self.contract:
            raise RuntimeError("no ArbExec configured")
        meta = opp.metadata or {}
        validated_mode = meta.get("validated_lender_mode")
        if validated_mode is None:
            raise RuntimeError(
                "validated lender mode missing — the adversarial simulation "
                "refuses to model an unvalidated lender mode (WS-B)"
            )
        mode = int(validated_mode)
        floor = meta.get("validated_profit_floor_wei")
        if not floor or int(floor) <= 0:
            raise RuntimeError(
                "validated profit floor missing — the adversarial simulation "
                "fails closed instead of deriving an unvalidated floor"
            )
        # DSS-WO-ENG-018-R1 §R1-C: the candidate transaction uses the SAME
        # amount-selection policy as the final mempool execution —
        # ``amountIn = 0`` with the contract computing its optimal borrow at
        # execution state (Exec.sol _determineBorrow). Inserting the
        # validator's positive quote amount here would simulate a DIFFERENT
        # amount-selection policy than the transaction actually submitted.
        # The validated retention floor and the validated mode are reused;
        # no quote call is added.
        from executor.builder import builder_tip_bps_for
        from validation.route_evidence import route_fees_pip
        fees = route_fees_pip(opp)
        if fees is None:
            raise RuntimeError(
                "route fee evidence unavailable — the adversarial simulation "
                "never invents fees (R1 §R1-B)"
            )
        raw = (
            0, int(floor),
            [self.w3.to_checksum_address(t) for t in opp.tokens],
            [self.w3.to_checksum_address(p) for p in opp.pools],
            [int(x) for x in fees],
            self.w3.to_checksum_address(opp.tokens[0]), mode,
        )
        tx = self.contract.functions.swap(
            raw, mode == 0, builder_tip_bps_for(opp.competition_level),
            int(block_number) + 1,
        ).build_transaction({
            "from": sender, "chainId": self.chain_id, "value": 0,
        })
        tx["to"] = self.w3.to_checksum_address(self.address)
        for k in ("nonce", "gas", "maxFeePerGas", "maxPriorityFeePerGas", "gasPrice"):
            tx.pop(k, None)
        return tx

    def simulate(self, opp, *, target_tx_hash: str, block_number: int) -> AdversarialResult:
        if not self.contract:
            return AdversarialResult(False, "rejected", "no ArbExec configured")
        try:
            latest = int(self.w3.eth.block_number)
            if latest != int(block_number):
                return AdversarialResult(False, "rejected", f"state moved from {block_number} to {latest}")
            # DSS-WO-ENG-015 R4: the sender address is the recorded PUBLIC
            # agent identity from the single wallet-custody path
            # (executor/signer.py). No key material is involved; when no
            # secret store is provisioned this fails closed exactly like
            # the legacy signer did.
            sender = self.w3.to_checksum_address(
                recorded_agent_address()
            )
            target = self.w3.eth.get_transaction(target_tx_hash)
            candidate = self._build_candidate_tx(opp, sender, block_number)
            calls = [self._tx_call(dict(target)), self._tx_call(candidate)]
            payload = [{"calls": calls}],
            # eth_simulateV1 is intentionally invoked through raw RPC because
            # web3.py versions differ in support for this extension.
            result = self.w3.provider.make_request("eth_simulateV1", [
                {"blockStateCalls": [{"calls": calls}], "validation": False, "traceTransfers": True},
                hex(int(block_number)),
            ])
            if result.get("error"):
                return AdversarialResult(False, "adversarial_rejected", str(result["error"]), backend="eth_simulateV1")
            blocks = result.get("result") or []
            call_results = blocks[0].get("calls", []) if blocks else []
            if len(call_results) < 2:
                return AdversarialResult(False, "adversarial_rejected", "incomplete simulation result", backend="eth_simulateV1")
            target_ok = call_results[0].get("status") == "0x1"
            candidate_ok = call_results[1].get("status") == "0x1"
            if not target_ok:
                return AdversarialResult(False, "target_rejected", "target transaction does not execute in simulated context", backend="eth_simulateV1")
            if not candidate_ok:
                err = call_results[1].get("error") or call_results[1].get("returnData") or "candidate reverted"
                return AdversarialResult(False, "adversarial_rejected", str(err), backend="eth_simulateV1")
            gas = int(str(call_results[1].get("gasUsed", 0)), 0)
            return AdversarialResult(True, "adversarial_simulated", gas_estimate=gas, backend="eth_simulateV1")
        except Exception as exc:
            return AdversarialResult(False, "adversarial_unavailable", str(exc), backend="eth_simulateV1")
