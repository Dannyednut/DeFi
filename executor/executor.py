"""
executor/executor.py
====================
Top-level arbitrage execution orchestrator (DSS-WO-ENG-015 R4).

The EXISTING multi-chain execution architecture is retained and
strengthened: this module consumes Opportunity objects and executes
profitable arbitrage through the single application execution path

    ExecutionRouter → ArbExecutor → Builder → Signer → Relay → Receipt/Result

The R1–R3 parallel execution-authorization architecture was retired by
DSS-WO-ENG-015 R4; the useful security work it introduced lives inside
the existing components:

  * the MASTER EXECUTION SWITCH (EXECUTE_ONCHAIN) is checked HERE, at
    every submission entry point, and again independently at the signer
    and the relay — no single refactored boundary is load-bearing alone;
  * every transaction is BUILT through the builder's policy validation
    (chain identity, configured arb recipient, zero native value, gas and
    monetary fee-exposure ceilings) — the batch path runs the SAME
    validation as the single path, so neither is a weaker alternative;
  * every transaction is SIGNED through executor/signer.py (the single
    authoritative wallet-loading path, wallet-identity binding, chain
    verification before AND immediately before signing);
  * every transaction is SUBMITTED through executor/relay.py (submission-
    time switch check, signed-payload provenance verification, chain
    recheck immediately before broadcast, fail-closed private submission).

Flow for each Opportunity:
  1. Master-switch check (fail closed: a refusal is a FAILED result)
  2. Extract arb_data and optimal_amount_in from metadata
     - 2-pool: arb_data comes from getProfit() via simulate_cycle()
     - 3+ pool: build arb_data from raw opp fields + golden section amount
     - mempool: amountIn=0 (the contract computes its optimal borrow);
       profit_wei is the canonical validated profit stamped by the
       pipeline (validated_profit_floor_wei → quote_profit_wei — the
       same precedence as the canonical economics enrichment) and it is
       also the contract-level minProfit guard; a candidate without a
       positive validated profit fails closed (DSS-WO-ENG-016 §3A)
  3. Refine optimal amount off-chain (may improve on on-chain estimate)
  4. Select lender (Aave → Balancer → pool flash swap)
  5. Profit gate: verify net profit > gas cost + min threshold
  6. Build EIP-1559 transaction (builder enforces the transaction policy)
  7. Sign (signer enforces switch/chain/custody)
  8. Relay (relay enforces switch/chain/provenance; direct or Flashbots)
  9. Log result + audit record

Thread safety: ArbExecutor is designed for single-threaded use within
process_block(). The ExecutionRouter runs exactly ONE execution worker
(async_workers is clamped to 1), so signing/submission is deliberately
SERIAL and each transaction's nonce is fetched fresh from the RPC
("pending" tag) at build time — no concurrent nonce race exists and no
nonce-reservation layer is needed (DSS-WO-ENG-017 §3B).
"""
from __future__ import annotations

import math
import time

from dataclasses import dataclass

from web3 import Web3
from eth_abi import decode
from eth_utils import to_bytes

from config import (
    CHAIN_ID, DEFAULT_GAS_UNITS, GAS_MULTIPLIER, MIN_PROFIT_USD,
    ARB_EXEC_ABI, FLASHBOTS_RPCS, get_chain, execution_enabled,
)
from logger import Opportunity
from tvl import token_price, token_price_evidence, _PRICE_EVIDENCE_MAX_AGE_SECONDS
from optimizer import get_optimal_amount, _get_amount_out
from utils.serializer import serialize
from .lender import (  # select_lender is no longer called at execution time (DSS-WO-ENG-018 WS-B); kept importable so existing patch targets remain valid
    LenderChoice, verify_lender_mode, select_lender, get_balancer_vault,
    balancer_flash_loan_fee_amount, balancer_flash_loan_fee_wad,
)
from .builder import (
    build_arb_data, build_execute_tx,
    build_batch_calls, build_execute_batch_tx,
    is_profitable_after_gas,           # canonical wrapper kept importable for compat/patching
    builder_tip_bps_for,
    estimate_fee_envelope, FeeEnvelope, fee_model_for,
    estimate_l1_data_fee, op_stack_l1_data_fee, SIGNED_TX_ENVELOPE_ALLOWANCE_BYTES,
    FEE_MODEL_OPSTACK,
    MIN_EXECUTION_PROFIT_USD,
)
from .signer import sign_transaction, get_sender
from .relay import (
    relay_transaction, wait_for_receipt, simulate_bundle, RelayResult,
)
from .errors import ExecutionRefused
from . import audit as execution_audit
from log import get_logger

log = get_logger("executor")

import warnings
warnings.filterwarnings("ignore", category=UserWarning, module="web3")

@dataclass
class ExecutionResult:
    success: bool
    tx_hash: str
    method: str           # relay method used: "direct" | "flashbots" | "refused"
    lender: str           # lender used
    amount_in: int        # actual amount borrowed
    profit_wei: int       # EXPECTED profit (validated floor) — never claimed as actual
    gas_cost_usd: float
    error: str = ""
    profit_usd: int | None = None      # expected profit usd
    summary: dict | None = None # for batched tx: number of failed tx
    receipt: dict | None = None
    # DSS-WO-ENG-018 WS-E: the outcome taxonomy keeps relay acceptance,
    # on-chain inclusion and confirmation distinct. success=True means the
    # execution is CONFIRMED (direct receipt with status 1); a relay
    # acceptance alone is outcome="submitted" with success=False — it is
    # never reported as executed before inclusion is confirmed.
    outcome: str = ""                  # "confirmed" | "reverted" | "submitted" | "" (pre-submission failure)
    gross_profit_confirmed_wei: int | None = None   # DONE event amt (gross, pre-tip)
    done_profit_token: str | None = None            # DONE event token (tip policy depends on it)
    builder_tip_paid_wei: int | None = None         # tip actually owed on the WETH path
    gas_used: int | None = None                     # receipt gasUsed (actual)
    effective_gas_price_wei: int | None = None      # receipt effectiveGasPrice (actual)
    gas_expenditure_native_wei: int | None = None   # gasUsed × effectiveGasPrice
    owner_net_pnl_token_wei: int | None = None      # gross − builder tip (token units; gas reported separately)

    def to_dict(self) -> dict:
        return {
            "success": self.success,
            "tx_hash": self.tx_hash,
            "method": self.method,          # relay method used
            "lender": self.lender,           # lender used
            "amount_in": self.amount_in,        # actual amount borrowed
            "profit_wei": self.profit_wei,       # expected profit
            "gas_cost_usd": self.gas_cost_usd,
            "error": self.error,
            "receipt": self.receipt,
            "outcome": self.outcome,
            "gross_profit_confirmed_wei": self.gross_profit_confirmed_wei,
            "done_profit_token": self.done_profit_token,
            "builder_tip_paid_wei": self.builder_tip_paid_wei,
            "gas_used": self.gas_used,
            "effective_gas_price_wei": self.effective_gas_price_wei,
            "gas_expenditure_native_wei": self.gas_expenditure_native_wei,
            "owner_net_pnl_token_wei": self.owner_net_pnl_token_wei,
        }


class ArbExecutor:
    """
    Consumes Opportunity objects and executes profitable arbitrage on-chain
    through the existing Builder → Signer → Relay path.

    Args:
        w3:       Web3 HTTP instance (reliable for tx submission).
        chain_id: Current chain ID (config.CHAIN_ID — the configured
                  network identity of the running process).
    """

    def __init__(self, w3: Web3, chain_id: int = CHAIN_ID):
        self.w3       = w3
        self.chain_id = chain_id
        self._chain   = get_chain(chain_id)

        self._arb_exec = None
        selected_address = self._chain.arb_exec_address
        if selected_address:
            self._arb_exec = w3.eth.contract(
                address=w3.to_checksum_address(selected_address),
                abi=ARB_EXEC_ABI,
            )
            log.info(f"ArbExecutor ready | contract={selected_address}")

            # Chain-aware relay SELECTION (which private-relay capability
            # this chain is configured for). Actual transport attachment
            # happens lazily inside the relay module on first private
            # submission — after the master switch, chain-identity and
            # provenance checks — never at import or construction time.
            relay_uri_available = self.chain_id in FLASHBOTS_RPCS
            try:
                from flashbots import FlashbotsWeb3, flashbot  # noqa: F401
                flashbot_available = True
            except ImportError:
                log.warning("Flashbots package not found; bundle relay disabled")
                flashbot_available = False
            self.use_flashbots = relay_uri_available and flashbot_available

        else:
            log.warning("ArbExecutor: no arb_exec_address configured — execution disabled")

    # ── enforcement helpers ──────────────────────────────────────────────

    @staticmethod
    def _validated_profit_wei(opp: Opportunity) -> int | None:
        """Resolve the canonical token-denominated profit floor.

        Missing-versus-invalid semantics mirror
        ``optimizer.opportunity_economics.enrich`` exactly: a dict lookup
        with a default only falls back when the key is ABSENT, so an
        explicitly present zero, negative or non-numeric value is INVALID
        evidence and fails closed — it is never silently replaced by
        another value that would weaken validation (DSS-WO-ENG-017 §2).

        Precedence (all tokenIn-denominated base units):
          1. ``validated_profit_floor_wei`` — the canonical validator's
             quote-retention floor (present → must be a positive integer);
          2. ``quote_profit_wei`` — the permitted positive validated quote
             fallback, used only when the floor key is genuinely absent;
          3. ``simulation_profit_wei`` — the detector's own token-
             denominated simulation profit, the enrichment chain's last
             evidence tier.

        Returns ``None`` when execution must not proceed (missing or
        invalid evidence → fail closed).
        """
        meta = opp.metadata or {}
        if "validated_profit_floor_wei" in meta:
            raw = meta["validated_profit_floor_wei"]
        elif "quote_profit_wei" in meta:
            raw = meta["quote_profit_wei"]
        else:
            raw = opp.simulation_profit_wei or 0
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    def _sign_evidence_stale_reason(self, meta: dict) -> "str | None":
        """R5-A: revalidate THE price observations the final economics check
        consumed, immediately before signing.

        ``final_price_evidence`` preserves the exact profit-token and
        wrapped-native observations (source, timestamp) used by
        ``_final_economics_check``. Their source timestamps are compared
        against the SAME ``_PRICE_EVIDENCE_MAX_AGE_SECONDS`` horizon the
        evidence boundary enforces — an observation that crossed the
        horizon between its read and the signature (during the check, or
        under any delay) refuses here. Missing, non-finite, future-dated
        or expired timestamps all refuse — enrichment-time prices are
        never resurrected, and no replacement prices are fetched after the
        economics have been calculated (a replacement basis would require
        a fresh economics and fee-budget calculation). Returns the refusal
        reason, or None when every observation is still verifiably fresh.
        """
        evidence = meta.get("final_price_evidence")
        if not isinstance(evidence, dict) or not evidence:
            return (
                "sign-time price evidence record missing (R5-A) — the final "
                "check's observations cannot be revalidated, refusing to sign"
            )
        try:
            now = time.time()
        except Exception:
            return "system clock unavailable at signing (R5-A)"
        horizon = _PRICE_EVIDENCE_MAX_AGE_SECONDS
        for label in ("profit_token", "native"):
            entry = evidence.get(label)
            if not isinstance(entry, dict) or not entry:
                return (
                    f"sign-time price evidence missing for {label} "
                    "(R5-A) — refusing to sign on unverifiable observations"
                )
            ts = entry.get("timestamp")
            if isinstance(ts, bool) or not isinstance(ts, (int, float)) \
                    or not math.isfinite(ts):
                return (
                    f"sign-time price timestamp invalid (non-numeric or "
                    f"non-finite) for {label} (R5-A) — refusing to sign"
                )
            if ts > now:
                return (
                    f"sign-time price timestamp is future-dated for {label} "
                    "(R5-A) — refusing to sign on impossible observations"
                )
            age = now - ts
            if age > horizon:
                return (
                    f"sign-time price observation for {label} EXPIRED: age "
                    f"{age:.1f}s exceeds the {horizon:.0f}s freshness horizon "
                    "(R5-A) — refusing to sign stale evidence, candidate "
                    "retained for pipeline revalidation"
                )
        return None

    def _break_even_budget(self, meta: dict, *, price: "float | None" = None,
                           native_price: "float | None" = None) -> tuple:
        """The opportunity's remaining profit budget in native wei, plus the
        reserved L1 data fee (DSS-WO-ENG-018-R1 §R1-F).

        budget = approved deterministic net (token) − configured minimum net
        profit (token), converted to native wei with the enrichment's OWN
        price/decimals evidence; the L1 data fee the enrichment reserved is
        returned separately so the construction-time break-even clamp can
        count it inside the same budget. ``(None, 0)`` when the economics
        evidence cannot support a budget — the caller then builds without
        the clamp only if the canonical gate has already approved the
        candidate.

        R4-A: the pre-sign re-check passes the CURRENT pre-sign price
        evidence (``price`` / ``native_price``) so the opportunity-specific
        fee budget is recomputed against the observations the signing
        decision actually uses — never the enrichment-time prices alone.
        """
        econ = meta.get("execution_economics") or {}
        try:
            net_token = int(econ["deterministic_net_token"])
            if price is None:
                price = float(econ["profit_token_price_usd"])
            decimals = int(econ["profit_token_decimals"])
            if native_price is None:
                native_price = float(econ["native_price_usd"])
        except (KeyError, TypeError, ValueError):
            return None, 0
        if price <= 0 or native_price <= 0 or decimals < 0:
            return None, 0
        # The configured minimum must REMAIN after the signed envelope's
        # worst-case spend: budget = net − MIN_PROFIT_USD (token units).
        min_token = int((float(MIN_PROFIT_USD) / price) * (10 ** decimals))
        budget_token = max(0, net_token - min_token)
        budget_native = int((budget_token / (10 ** decimals)) * price / native_price * 1e18)
        l1_reserved = int(econ.get("l1_data_fee_wei", 0) or 0)
        return budget_native, l1_reserved

    def _requote_actual_borrow(self, opp: Opportunity, token_in: str,
                               fees_pip: list, mode: int, meta: dict):
        """R3-B + R4-B: requote the candidate at the CURRENT state with the
        SAME amount-selection policy the final transaction uses
        (``amountIn = 0`` — the contract's _determineBorrow computes the
        optimal borrow), so the repayment economics are tied to the borrow
        the candidate will ACTUALLY use — never a previous quote's amount
        read from stale metadata.

        Returns ``(amount_in_raw, profit_wei, loan_fee_wei, pre_sign_wad,
        validated_wad)`` or ``None`` when the actual borrow or its fee
        cannot be established reliably (economics stay unresolved; the
        caller refuses to sign):

        * mode 0 — the CURRENT ProtocolFeesCollector fee percentage is
          resolved THROUGH THE EXISTING on-chain lookup at the pre-sign
          boundary (R4-B) — an earlier WAD recorded in metadata is kept as
          provenance only and is NEVER reused as if it were current; the
          fee is the R2 ``mulUp`` ceiling over the FRESH borrow with the
          CURRENT WAD. A failed live read refuses (no fallback to the
          earlier value);
        * mode 1 — ``loan_fee_wei`` is 0 (a pool flash swap carries no
          Balancer flash-loan fee) and both WADs are None.
        """
        try:
            raw = (
                0,
                0,
                [self.w3.to_checksum_address(t) for t in opp.tokens],
                [self.w3.to_checksum_address(p) for p in opp.pools],
                [int(x) for x in fees_pip],
                self.w3.to_checksum_address(token_in),
                int(mode),
            )
            ad, profit = self._arb_exec.functions.yieldOut(raw).call()
            amount_in_raw = int(ad[0])
            profit_wei = int(profit)
            if amount_in_raw <= 0 or profit_wei <= 0:
                return None
            if mode == 0:
                validated_wad = meta.get("balancer_flash_loan_fee_wad")
                # R4-B: the CURRENT fee percentage — resolved live, even when
                # an earlier WAD exists in metadata. The earlier value
                # describes the state at enrichment; the contract will charge
                # the collector's CURRENT percentage at execution.
                pre_sign_wad = balancer_flash_loan_fee_wad(self.w3, self.chain_id)
                if pre_sign_wad is None:
                    return None  # live fee unreadable — fail closed, never reuse
                loan_fee_wei = balancer_flash_loan_fee_amount(amount_in_raw, int(pre_sign_wad))
            else:
                validated_wad, pre_sign_wad = None, None
                loan_fee_wei = 0
            return amount_in_raw, profit_wei, loan_fee_wei, pre_sign_wad, validated_wad
        except Exception as exc:
            log.debug("R3-B requote failed: %s", exc)
            return None

    def _final_economics_check(self, meta: dict, *, gas_units_for_cost: int,
                               calldata: bytes, approved_envelope: FeeEnvelope | None,
                               loan_fee_override: int | None = None,
                               fresh_prices: "dict | None" = None) -> tuple:
        """Pre-sign re-check of canonical net profit on the EXACT transaction
        about to be signed (DSS-WO-ENG-018-R1 §R1-D/§R1-F).

        * gas evidence: the Flashbots simulation's measured gas for the exact
          tx when available, else the execution-grade estimate economics used;
        * expected price: the APPROVED envelope (carried from economics) —
          a fresh envelope whose effective price exceeds the approved basis
          is a REFUSAL (never submit at a higher expected price than the
          approval), and its lower price is used only when it is genuinely
          cheaper;
        * L1 data fee: the EXACT GasPriceOracle fee over the BUILT calldata
          plus the signed-envelope allowance (OP Stack chains; the estimate/
          receipt basis already includes it on Arbitrum).

        Returns ``(ok, reason)`` — ``ok=False`` means the candidate must NOT
        be signed or submitted.
        """
        econ = meta.get("execution_economics") or {}
        # DSS-WO-ENG-018-R4 §R4-A: the prices the signing decision uses come
        # from the CURRENT pre-sign evidence (source+timestamp verified
        # within the freshness horizon by the caller) — the enrichment-time
        # prices stored in metadata are never reused as current evidence at
        # the signing boundary.
        if (not isinstance(fresh_prices, dict)
                or not fresh_prices.get("profit_token")
                or not fresh_prices.get("native")):
            return False, (
                "pre-sign price freshness evidence unavailable (R4-A) — "
                "expired, missing or unverifiable price observations are "
                "never reused as current evidence; refresh failed or no "
                "reliable market observation"
            )
        try:
            gross_token = int(econ["gross_profit_token"])
            gas_price_wei = int(econ["gas_price_wei"])
            protocol = int(econ["protocol_cost_token"])
            tip = int(econ["builder_tip_token"])
            buffer = int(econ["execution_buffer_token"])
            price = float(fresh_prices["profit_token"]["price_usd"])
            decimals = int(econ["profit_token_decimals"])
            native_price = float(fresh_prices["native"]["price_usd"])
        except (KeyError, TypeError, ValueError):
            return False, "canonical economics evidence unavailable for the final re-check"
        if price <= 0 or native_price <= 0:
            return False, "pre-sign price evidence invalid (R4-A)"

        # DSS-WO-ENG-018-R3 §R3-B: the loan fee comes from the FRESH requote
        # of the actual borrow at the current state — never from the stale
        # metadata amount (``flashloan_fee_token``), because the contract
        # recomputes the borrow at execution state. Without fresh requote
        # evidence the repayment fee is unestablishable → refuse.
        if loan_fee_override is None:
            return False, (
                "actual borrow repayment fee not established by requote "
                "(R3-B) — the stale metadata loan fee is never reused"
            )
        loan = max(0, int(loan_fee_override))

        # R1 §R1-F: never submit at a higher EXPECTED effective price than
        # the approval basis. With no carried envelope, resolve the current
        # one; a higher effective price means state moved past the approval
        # — revalidation, not silent approval.
        approved_price = gas_price_wei
        if approved_envelope is None:
            fresh = estimate_fee_envelope(self.w3)
            if fresh is None:
                return False, "fee basis unresolved at construction (no approved envelope)"
            if fresh.effective_gas_price_wei > gas_price_wei:
                return False, (
                    f"current effective price {fresh.effective_gas_price_wei} exceeds the "
                    f"approved basis {gas_price_wei} — revalidation required (R1 §R1-F)"
                )
            approved_price = fresh.effective_gas_price_wei

        # R1 §R1-E: exact L1 data fee over the BUILT payload (OP Stack); on
        # Arbitrum/EIP-1559 models estimate_l1_data_fee returns 0 (the
        # estimate/receipt basis already includes the component).
        try:
            chain_id = int(getattr(self, "chain_id", 0) or 0)
        except (TypeError, ValueError):
            chain_id = 0
        payload = bytes(calldata) + b"\xff" * SIGNED_TX_ENVELOPE_ALLOWANCE_BYTES
        l1_exact = estimate_l1_data_fee(self.w3, chain_id, payload)
        if l1_exact is None:
            return False, "L1 data fee cannot be established for the built transaction"

        gas_native = max(0, int(gas_units_for_cost)) * approved_price + max(0, l1_exact)
        gas_token = int((gas_native / 1e18) * native_price / max(price, 1e-18) * (10 ** decimals))
        from optimizer.execution_economics import ExecutionEconomics as _EE
        net_token = _EE(
            gross_profit_wei=gross_token,
            gas_cost_wei=gas_token,
            flashloan_fee_wei=loan,
            protocol_cost_wei=protocol,
            builder_tip_wei=tip,
            execution_buffer_wei=buffer,
        ).deterministic_net_wei
        net_usd = (net_token / (10 ** decimals)) * price
        if net_usd < float(MIN_PROFIT_USD):
            return False, (
                f"final exact-simulation economics net ${net_usd:.6f} below the configured "
                f"minimum ${MIN_PROFIT_USD:.2f} — candidate not submitted (R1 §R1-D)"
            )
        # The EXPECTED spend must also fit the break-even budget — recomputed
        # against the CURRENT pre-sign prices (R4-A), so a refreshed price
        # basis re-derives the opportunity-specific budget, not the stale one.
        budget_native, l1_reserved = self._break_even_budget(
            meta, price=price, native_price=native_price)
        if budget_native is not None and gas_native > budget_native:
            return False, (
                f"expected spend {gas_native} wei exceeds the remaining profit budget "
                f"{budget_native} wei — candidate not submitted (R1 §R1-F)"
            )
        return True, f"final net ${net_usd:.6f} (gas {gas_units_for_cost}×{approved_price} + L1 {l1_exact})"

    @staticmethod
    def _contract_min_profit(meta_min_profit: object, validated_floor_wei: int) -> int:
        """Resolve the contract-level ``ArbData.minProfit``.

        The canonical validated floor is ALWAYS the authoritative minimum.
        The one retained stricter value is the detector's metadata
        ``min_profit``: CycleDetector writes its estimated gas cost there
        in tokenIn base units ONLY when tokenIn is the chain's wrapped
        native (otherwise 0), so its origin and token denomination are
        verified (DSS-WO-ENG-017 §2.7). A malformed value is ignored
        rather than trusted; a smaller value never lowers the floor.
        """
        try:
            stricter = int(meta_min_profit) if meta_min_profit is not None else 0
        except (TypeError, ValueError):
            log.debug(
                "ignoring non-integer metadata min_profit=%r — the "
                "validated floor stays the contract minimum",
                meta_min_profit,
            )
            stricter = 0
        return max(stricter, int(validated_floor_wei))

    @staticmethod
    def _refused_result(error: str) -> ExecutionResult:
        """A refused attempt is an explicit FAILED result — never a success
        and never a silent skip."""
        return ExecutionResult(
            success=False, tx_hash="", method="refused", lender="",
            amount_in=0, profit_wei=0, gas_cost_usd=0.0, error=error,
        )

    def _audit(self, purpose: str, result: ExecutionResult | None, target: str | None = None) -> None:
        """Append one attempt/outcome record to the execution audit log.

        Attempts in an ENABLED execution context are always accounted for —
        successful, refused, failed and uncertain alike — and so are
        ordinary preflight skips, recorded as the distinct outcome
        "skipped": the opportunity was rejected before any execution
        attempt, so nothing was built, signed or submitted (DSS-WO-ENG-016
        §3B — this must never raise, and it never masks the actual
        execution outcome). Refusals that happen because the master switch
        is DISABLED keep the historical disabled-run behaviour: nothing is
        written, nothing executes, and the refusal is still visible in the
        returned result and the log stream.
        """
        if not execution_enabled():
            return
        if result is None:
            # Preflight skip: rejected/skipped before any execution
            # attempt. Distinct from "refused" (an attempt the policy
            # blocked) and "failed" (an attempt that errored).
            outcome = "skipped"
        elif result.method == "refused":
            outcome = "refused"
        elif getattr(result, "outcome", "") == "submitted":
            # DSS-WO-ENG-018 WS-E: relay acceptance alone — recorded as its
            # own distinct audit outcome, never as success (inclusion not
            # confirmed) and never as an execution failure.
            outcome = "submitted"
        else:
            outcome = "success" if result.success else "failed"
        try:
            execution_audit.record_execution(
                purpose=purpose,
                chain_id=self.chain_id,
                target=target,
                function=None,
                estimated_gas=None,
                actual_gas_used=None,
                tx_hash=(result.tx_hash or None) if result is not None else None,
                outcome=outcome,
                error=(result.error or None) if result is not None else None,
                max_fee_exposure_wei=None,
            )
        except Exception as exc:  # auditing must never mask the outcome
            log.error(
                "failed to write execution audit record for %s: %s",
                purpose, type(exc).__name__,
            )

    # ── public entry points ──────────────────────────────────────────────

    def submit(self, opp: Opportunity) -> ExecutionResult | None:
        """
        Attempt to execute an arbitrage opportunity.

        Outcome taxonomy (DSS-WO-ENG-016 §3B — four distinct categories,
        never conflated):
          * None                      — the opportunity was rejected or
                                        skipped BEFORE any execution attempt
                                        (preflight: no route, no viable
                                        amount/profit, failed simulation);
                                        nothing was built, signed or
                                        submitted;
          * ExecutionResult(method="refused") — an attempt the policy
                                        REFUSED (master switch, builder
                                        policy, signer or relay gate);
          * ExecutionResult(success=False)    — an attempt that FAILED
                                        (build/sign/submit error, or an
                                        on-chain revert);
          * ExecutionResult(success=True)     — a successful or still
                                        uncertain submission outcome.

        The master execution switch is checked at this boundary; the signer
        and the relay check it again independently at theirs.
        """
        if not self._arb_exec:
            return None

        if not execution_enabled():
            log.warning("Execution refused: EXECUTE_ONCHAIN is disabled (executor boundary)")
            result = self._refused_result("execution disabled (EXECUTE_ONCHAIN)")
            self._audit("arb_execution", result)
            return result

        try:
            result = self._execute(opp)
        except ExecutionRefused as e:
            log.warning(f"Execution refused: {e}")
            result = self._refused_result(str(e))
            self._audit("arb_execution", result)
            return result
        except Exception as e:
            log.error(f"Executor error: {e}")
            result = ExecutionResult(
                success=False, tx_hash="", method="", lender="",
                amount_in=0, profit_wei=0, gas_cost_usd=0.0, error=str(e),
            )
        self._audit("arb_execution", result)
        return result

    def submit_batch(self, opps: list[Opportunity], block_number: int) -> ExecutionResult | None:
        """
        Attempt to execute a batch of arbitrage opportunities as ONE combined
        transaction. The batch route uses the SAME builder validation, signer
        and relay as the single-opportunity route — it cannot bypass the
        transaction policy.
        """
        if not self._arb_exec:
            return None

        if not execution_enabled():
            log.warning("Batch execution refused: EXECUTE_ONCHAIN is disabled (executor boundary)")
            result = self._refused_result("execution disabled (EXECUTE_ONCHAIN)")
            self._audit("arb_batch_execution", result)
            return result

        try:
            result = self._execute_batch(opps, block_number)
        except ExecutionRefused as e:
            log.warning(f"Batch execution refused: {e}")
            result = self._refused_result(str(e))
            self._audit("arb_batch_execution", result)
            return result
        except Exception as e:
            log.error(f"Executor error: {e}")
            result = ExecutionResult(
                success=False, tx_hash="", method="", lender="",
                amount_in=0, profit_wei=0, gas_cost_usd=0.0, error=str(e),
            )
        self._audit("arb_batch_execution", result)
        return result

    # ── execution pipeline ───────────────────────────────────────────────

    def _execute(self, opp: Opportunity, for_batch = False) -> ExecutionResult | None:
        meta          = opp.metadata or {}
        # DSS-WO-ENG-018-R2 §R2-B: discovery output (`meta["arb_data"]` — the
        # detector's mode-0 getProfit()/yieldOut tuple) is NEVER consumed at
        # construction. The final transaction is built from the VALIDATED
        # candidate evidence: validated mode, validated amount evidence,
        # validated profit floor, the opp's own route and the ONE normalized
        # ordered fee array — preserved together.
        # DSS-WO-ENG-018-R2 §R2-C: the fee array comes from the same
        # normalized route-fee evidence validation and adversarial simulation
        # use — never re-read from raw metadata, never defaulted to an empty
        # array for a route with pools.
        from validation.route_evidence import route_fees_pip
        fees_pip = route_fees_pip(opp)
        if fees_pip is None:
            log.debug(
                "Skipping: normalized route fee evidence missing/invalid for a "
                "%d-pool route — the executor never invents fees or re-reads "
                "raw metadata (R2 §R2-C)", len(opp.pools or []),
            )
            return [None] * 4 if for_batch else None

        # ── R4-D: complete quote-mode evidence. A successful validated quote
        # must identify the lender mode its resolved amount belongs to and be
        # explicitly recorded as RETURNED. Missing or contradictory evidence
        # fails closed BEFORE transaction construction — a resolved amount
        # without its mode (or with a mode contradicting the validated
        # lender mode) is stale/mixed evidence, never a construction basis.
        validated_mode = meta.get("validated_lender_mode")
        quote_raw = meta.get("quote_amount_in_raw")
        quote_mode = meta.get("quote_amount_in_mode")
        if not meta.get("quote_returned"):
            log.debug(
                "Skipping: the quote is not recorded as RETURNED — no "
                "amount evidence exists, failing closed (R4-D)"
            )
            return [None] * 4 if for_batch else None
        if quote_raw is None or int(quote_raw) <= 0:
            log.debug(
                "Skipping: validated quote amount missing/non-positive — "
                "no resolved borrow evidence, failing closed (R4-D)"
            )
            return [None] * 4 if for_batch else None
        if quote_mode is None:
            log.debug(
                "Skipping: quote mode evidence missing — the resolved amount "
                "does not identify its lender mode, failing closed (R4-D)"
            )
            return [None] * 4 if for_batch else None
        if int(quote_mode) != int(validated_mode):
            log.debug(
                "Skipping: quote mode %s contradicts the validated lender "
                "mode %s — mixed stale evidence, failing closed (R4-D)",
                quote_mode, validated_mode,
            )
            return [None] * 4 if for_batch else None

        # ── R3-E: validated-context reconciliation — construction can never
        # extend an older validation's lifetime. The validator simulated the
        # candidate at ``validation_block`` with ``validUntilBlock =
        # validation_block + 1``; the built transaction carries exactly that
        # window, and when the chain head has moved beyond it the validated
        # context no longer describes the execution state — fail closed and
        # retain the candidate for revalidation (the pipeline re-validates
        # every cycle; the candidate stays visible in research/shadow).
        validation_block = meta.get("validation_block")
        if validation_block is None:
            log.debug(
                "Skipping: no validated context (validation_block absent) — "
                "construction cannot establish a validUntil window (R3-E)"
            )
            return [None] * 4 if for_batch else None
        # ── R4-C: canonical validation block hash. A block NUMBER alone does
        # not prove the validated state is the chain's canonical state at
        # that height (a reorged/uncles side-block can share the height).
        # The stored hash must match the canonical block read at the
        # recorded validation height.
        validation_hash = meta.get("validation_block_hash")
        if not validation_hash:
            log.debug(
                "Skipping: validated block hash absent — a block number "
                "alone is not canonical-state evidence, failing closed "
                "(R4-C)"
            )
            return [None] * 4 if for_batch else None
        try:
            canonical_block = self.w3.eth.get_block(int(validation_block))
            canonical_raw = (canonical_block or {}).get("hash") if hasattr(canonical_block, "get") else getattr(canonical_block, "hash", None)
        except Exception:
            canonical_raw = None
        def _norm_hash(h):
            s = h.hex() if hasattr(h, "hex") and not isinstance(h, str) else str(h)
            return s.lower().replace("0x", "", 1) if s.lower().startswith("0x") else s.lower()
        if canonical_raw is None or _norm_hash(canonical_raw) != _norm_hash(validation_hash):
            log.debug(
                "Skipping: validated context hash mismatch or unreadable at "
                "block %s — the validated state is not the canonical chain "
                "state, failing closed (R4-C)", validation_block,
            )
            return [None] * 4 if for_batch else None
        try:
            validation_block = int(validation_block)
            valid_until = validation_block + 1
            head_block = int(self.w3.eth.block_number)
        except (TypeError, ValueError):
            log.debug(
                "Skipping: validated context or chain head unresolvable — "
                "failing closed (R3-E)"
            )
            return [None] * 4 if for_batch else None
        if head_block > valid_until:
            log.debug(
                "Skipping: validated context expired (head %d beyond the "
                "validated window %d) — revalidation required, no silent "
                "lifetime extension (R3-E)", head_block, valid_until,
            )
            return [None] * 4 if for_batch else None

        from_mempool  = meta.get("is_mempool", False)
        trigger_tx    = meta.get("trigger_tx", "")
        hop_count     = meta.get("hop_count", len(opp.pools))
        gas_cost_usd  = opp.gas_cost_usd if opp.gas_cost_usd is not None else 0.0

        # DSS-WO-ENG-018 WS-C: the ONE shared builder-tip policy — the same
        # bps canonical economics priced (the contract pays the tip only on
        # the WETH-profit path). Competition percentages unchanged.
        builder_tip_bps = builder_tip_bps_for(opp.competition_level)

        # DSS-WO-ENG-018 WS-A.4: the transaction gas limit comes from
        # execution-grade evidence for the ACTUAL selected mode — the
        # adversarial measurement of that mode when present, else the
        # validated exact-transaction estimate — never stale detector
        # heuristics (``gas_units`` detector metadata is no longer consulted
        # for execution).
        if meta.get("adversarial_gas_units"):
            final_gas_estimate = int(meta["adversarial_gas_units"])
            gas_units_source = "adversarial_simulation"
        elif meta.get("validated_gas_units"):
            final_gas_estimate = int(meta["validated_gas_units"])
            gas_units_source = "validated_estimate"
        else:
            log.debug(
                "Skipping: no execution-grade gas evidence "
                "(validated_gas_units/adversarial_gas_units absent — failing "
                "closed instead of using a detector heuristic)"
            )
            return [None] * 4 if for_batch else None

        # DSS-WO-ENG-018 WS-A.5: a JUSTIFIED gas-limit margin. The estimate
        # above is a point measurement at validation/simulation state; the
        # executing transaction can consume more gas when state drifts before
        # inclusion (especially for backruns executing after the target).
        # The margin is the EXISTING chain-policy constant GAS_MULTIPLIER
        # (config, env-tunable, default 1.2) — no invented multiplier — and
        # it is an execution-completion allowance on the LIMIT only; canonical
        # economics still cost gas at the estimate × the expected effective
        # gas price, never at the margined limit.
        gas_units = -(-final_gas_estimate * int(round(GAS_MULTIPLIER * 1000)) // 1000)  # ceil
        if gas_units <= final_gas_estimate:
            gas_units = final_gas_estimate

        token_in  = opp.tokens[0] if opp.tokens else ""
        pools     = opp.pools
        tokens    = opp.tokens
        min_profit    = meta.get("min_profit", 0)

        if not token_in or not pools:
            log.debug("Skipping: missing token_in or pools")
            return None

        # ── Authoritative validated profit floor (DSS-WO-ENG-017 §2) ──────────
        # ONE consistent policy for ordinary and mempool candidates alike:
        # the canonical validation evidence is the only source of the
        # contract-level minimum, and missing or invalid evidence fails
        # closed here — before any transaction is built, signed or
        # submitted. minProfit is compared by Exec.sol against the cycle
        # profit denominated in the BORROWED tokenIn's base units
        # (contracts/Exec.sol `NoProfit` checks); the values below are
        # token-denominated and must never be replaced by native-currency
        # gas figures.
        validated_floor_wei = self._validated_profit_wei(opp)
        if validated_floor_wei is None:
            log.debug(
                "Skipping: no positive validated profit floor "
                "(validated_profit_floor_wei/quote_profit_wei absent or "
                "invalid — failing closed)"
            )
            return [None] * 4 if for_batch else None

        if from_mempool:
            # ── Step 2: lender mode — the VALIDATED mode, never re-selected ────
            # DSS-WO-ENG-018 WS-B: mempool candidates are validated with the
            # pool flash-swap lender (mode 1, the executor's deliberate
            # mempool policy) and the SAME mode is carried into economics,
            # adversarial simulation and construction. Re-selecting here
            # could silently swap in an unvalidated mode after liquidity
            # changed; a missing validated mode fails closed.
            validated_mode = meta.get("validated_lender_mode")
            if validated_mode is None:
                log.debug("Skipping: no validated lender mode for mempool candidate")
                return [None] * 4 if for_batch else None
            mode = int(validated_mode)
            lender = LenderChoice(
                force_balancer=(mode == 0),
                mode=mode,
                lender_name="balancer" if mode == 0 else "pool_flash_swap",
            )

            # DSS-WO-ENG-018 WS-B: mempool path lets the contract compute its
            # optimal borrow (amountIn = 0).
            amount_in = 0

            # Authoritative validated profit for a promoted mempool candidate
            # (DSS-WO-ENG-016 §3A, unit policy DSS-WO-ENG-017 §2).
            # PendingOpportunity.to_opportunity() emits NO executor
            # economics — the value only exists once the canonical pipeline
            # promoted the candidate (OpportunityEngine.process_candidates →
            # validate_many → enrich): the validated profit floor (the
            # contract-quote retention floor), resolved with the SAME
            # missing-vs-invalid precedence as the canonical economics
            # enrichment (optimizer.opportunity_economics.enrich) by
            # _validated_profit_wei above. There is no invented fallback and
            # no silent zero: a candidate without a positive validated
            # profit fails closed before anything is built.
            profit_wei = validated_floor_wei

            # The validated profit floor is also the contract-level guard
            # (ArbData.minProfit): ArbExec.swap() reverts unless the actual
            # profit reaches it, so a promoted candidate can execute with
            # the validator's controlled quote-drift allowance but never
            # unprofitably. A later successful Flashbots simulation never
            # overwrites or weakens this floor (DSS-WO-ENG-017 §2).
            min_profit = self._contract_min_profit(min_profit, profit_wei)

            # DSS-WO-ENG-018 WS-D: the mempool path answers to the SAME
            # canonical economics decision as the ordinary path (the
            # enrichment already priced gas at the expected effective price,
            # the WETH builder tip and the flash-loan fee).
            if not meta.get("economics_profitable", False):
                log.debug(
                    "Skipping: canonical economics not profitable/unresolved "
                    "(status=%s reason=%s)",
                    meta.get("economics_status"),
                    meta.get("economics_unresolved_reason"),
                )
                return [None] * 4 if for_batch else None

            arb_data = build_arb_data(
                ad_tuple=None,
                opp_tokens=list(tokens),
                opp_pools=list(pools),
                opp_fees_pip=fees_pip,
                amount_in=amount_in,
                token_in=token_in,
                mode=lender.mode,
                min_profit=min_profit,
            )
            log.info(f"Executing mempool arb | lender={lender.lender_name} mode={lender.mode} token_in={token_in} hops={hop_count} profit_wei={profit_wei}")
        else:
            # ── Step 1: amount-selection policy — ONE policy for every path ─────
            # DSS-WO-ENG-018-R2 §R2-B: the validated quote, the adversarial
            # candidate and the FINAL transaction all share the same
            # amount-selection policy — ``amountIn = 0``, the contract computes
            # its optimal borrow at execution state (Exec.sol
            # _determineBorrow). The VALIDATED amount (``quote_amount_in_raw``
            # — the amount the contract resolved for the validated mode at
            # validation state) is preserved as the evidence bundle together
            # with the validated mode, route, fee array and profit floor: it
            # is the lender-feasibility basis and the canonical-economics
            # loan basis. Discovery ``arb_data`` amounts and optimizer
            # fallback amounts are never substituted into the transaction.
            validated_amount = meta.get("quote_amount_in_raw")
            if validated_amount is None or int(validated_amount) <= 0:
                log.debug(
                    "Skipping: validated amount evidence missing (the winning "
                    "quote's resolved amountIn) — failing closed, discovery "
                    "amounts are never substituted"
                )
                return [None] * 4 if for_batch else None
            validated_amount = int(validated_amount)
            quote_mode = meta.get("quote_amount_in_mode")
            if quote_mode is not None and int(quote_mode) != meta.get("validated_lender_mode"):
                log.debug(
                    "Skipping: validated amount evidence inconsistent (quote "
                    "mode %s != validated lender mode %s) — mixed stale "
                    "evidence, failing closed",
                    quote_mode, meta.get("validated_lender_mode"),
                )
                return [None] * 4 if for_batch else None
            amount_in = 0
            profit_wei = validated_floor_wei
            min_profit = self._contract_min_profit(min_profit, validated_floor_wei)

            # ── Step 2: lender mode — the VALIDATED mode, verified ─────────────
            # DSS-WO-ENG-018 WS-B: ordinary candidates carry the mode the
            # validator confirmed (validated_lender_mode). The executor does
            # NOT re-run lender selection (the old re-selection could choose
            # a DIFFERENT mode than validation when Balancer liquidity
            # changed); instead it verifies the validated mode is still
            # feasible for the VALIDATED amount and FAILS CLOSED otherwise —
            # a silent substitution of the other, unvalidated mode is never
            # allowed.
            validated_mode = meta.get("validated_lender_mode")
            if validated_mode is None:
                log.debug("Skipping: no validated lender mode — failing closed")
                return [None] * 4 if for_batch else None
            mode = int(validated_mode)
            if not verify_lender_mode(self.w3, self.chain_id, token_in, validated_amount, mode):
                log.debug(
                    "Skipping: validated lender mode %d no longer feasible for "
                    "the validated amount=%d (execution-relevant state changed) "
                    "— revalidation required, no mode substitution",
                    mode, validated_amount,
                )
                return [None] * 4 if for_batch else None
            lender = LenderChoice(
                force_balancer=(mode == 0),
                mode=mode,
                lender_name="balancer" if mode == 0 else "pool_flash_swap",
            )
            log.debug(f"Lender (validated): {lender.lender_name} mode={lender.mode}")

            # ── Step 3: Profit gate — ONE canonical economics decision ─────────
            # DSS-WO-ENG-018 WS-D: the authoritative minimum-net-profit
            # decision is the canonical economics enrichment
            # (ExecutionEconomics — gross − gas at the expected effective
            # price − loan fee − protocol − builder tip − buffer) evaluated
            # against the env-configured MIN_PROFIT_USD. The old
            # is_profitable_after_gas here was a SECOND independent
            # calculation with a native-price fallback on unknown tokens.
            # An unresolved or unprofitable economics status fails closed.
            if not meta.get("economics_profitable", False):
                log.debug(
                    "Skipping: canonical economics not profitable/unresolved "
                    "(status=%s reason=%s)",
                    meta.get("economics_status"),
                    meta.get("economics_unresolved_reason"),
                )
                return [None] * 4 if for_batch else None

            # ── Step 4: Build ArbData from the VALIDATED candidate evidence ────
            # No discovery tuple, no optimizer amount: the same route the
            # validator quoted, the same ordered fee array, the same mode,
            # the same profit floor, the same amount-selection policy
            # (amountIn = 0) as the simulated candidate (R2 §R2-B).
            arb_data = build_arb_data(
                ad_tuple=None,
                opp_tokens=list(tokens),
                opp_pools=list(pools),
                opp_fees_pip=fees_pip,
                amount_in=amount_in,
                token_in=token_in,
                mode=lender.mode,
                min_profit=min_profit,
            )

        # ── Simulate transaction (Flashbots chains only) ─────────────────
        sim_result = {}
        if self.use_flashbots:
            log.debug(f"Simulating arb | lender={lender.lender_name} mode={lender.mode} amount={amount_in} hops={hop_count}")
            sim_result = self.execution_simulation(
                arb_data=arb_data,
                force_balancer=lender.force_balancer,
                builder_tip=builder_tip_bps,
                gas_units=gas_units,
                target_block=opp.block_number + 1,
                target_tx=trigger_tx if from_mempool else "",
            )
            if not sim_result or not sim_result.get("success"):
                error = sim_result.get("error") if sim_result else "Unknown simulation error"
                log.debug(f"Skipping: simulation failed | error={error}")
                return [None] * 4 if for_batch else None

            log.debug(f"Simulation success | gas_used={sim_result.get('gas_used')} gas_fee_wei={sim_result.get('gas_fee_wei')}")

            # DSS-WO-ENG-017 §2: a successful Flashbots simulation must NOT
            # overwrite or weaken the validated profitability floor.
            #   * sim_result["gas_fee_wei"] (Flashbots gasFees) is NATIVE-
            #     currency wei — ArbData.minProfit is compared by Exec.sol
            #     against profit denominated in the BORROWED tokenIn's base
            #     units. The two denominations are unrelated, so a gas fee
            #     must never be assigned to minProfit (it could weaken the
            #     guard below the floor or harden it into a guaranteed
            #     revert above the simulated profit).
            #   * The simulation runs the REAL contract with minProfit =
            #     validated floor, so success itself proves the simulated
            #     profit reaches the floor (Exec.sol reverts otherwise).
            #   * Simulation gas economics stay in the off-chain
            #     economics/profitability assessment
            #     (is_profitable_after_gas / execution_economics); only the
            #     gas LIMIT estimate is refined from the measured gas_used.
            gas_units = sim_result.get("gas_used", gas_units)
            if sim_result.get("gas_used"):
                # DSS-WO-ENG-018 WS-A.5: the Flashbots simulation measured the
                # EXACT constructed transaction (same arb_data, validated
                # mode, tip); the same documented GAS_MULTIPLIER margin
                # applies to this final measurement too, so the limit keeps
                # its state-drift allowance. Economics still cost gas at the
                # unmargined estimate × the expected effective price.
                sim_gas = int(sim_result["gas_used"])
                margined = -(-sim_gas * int(round(GAS_MULTIPLIER * 1000)) // 1000)
                gas_units = max(gas_units, margined)
                gas_units_source = "flashbots_simulation"

        if for_batch:
            return arb_data, gas_units, gas_cost_usd, builder_tip_bps

        # ── Step 5: Build transaction (builder enforces the tx policy) ────────
        try:
            sender = get_sender()
        except ExecutionRefused as e:
            log.error(f"Cannot execute: {e}")
            raise

        # DSS-WO-ENG-018-R1 §R1-F: construction uses the SAME fee envelope
        # canonical economics were approved against (carried in metadata) —
        # ONE envelope for economics and construction, so the signed
        # transaction can never target a higher expected effective price
        # than the approval basis. Without a carried envelope a fresh one is
        # resolved here and the final re-check below enforces the approved-
        # price rule and recomputes economics against it before signing.
        env_meta = meta.get("gas_fee_envelope") or None
        approved_envelope = None
        if env_meta:
            try:
                approved_envelope = FeeEnvelope(
                    base_fee_wei=int(env_meta["base_fee_wei"]),
                    priority_fee_wei=int(env_meta["priority_fee_wei"]),
                    effective_gas_price_wei=int(env_meta["effective_gas_price_wei"]),
                    max_fee_per_gas_wei=int(env_meta["max_fee_per_gas_wei"]),
                )
            except (KeyError, TypeError, ValueError):
                approved_envelope = None  # fall through to a fresh basis + re-check
        fee_budget_wei, l1_reserved_wei = self._break_even_budget(meta)

        tx = build_execute_tx(
            w3=self.w3,
            arb_exec = self._arb_exec,
            arb_data=arb_data,
            force_balancer=lender.force_balancer,
            builder_tip_bps=builder_tip_bps,
            sender=sender,
            gas_units=gas_units,
            fee_envelope=approved_envelope,
            fee_budget_wei=fee_budget_wei,
            l1_data_fee_wei=l1_reserved_wei,
            valid_until_block=valid_until,
        )

        # ── Step 5c (R3-B): tie the repayment economics to the ACTUAL borrow.
        # The final transaction carries amountIn = 0: the contract recomputes
        # the optimal borrow at execution state, so a state change CAN produce
        # a different borrow and repayment fee than the validated quote
        # described. Before signing, requote the candidate at the CURRENT
        # state (the same amountIn = 0 policy) and recompute the Balancer
        # repayment fee over the FRESH borrow with the R2 mulUp ceiling — the
        # final pre-sign re-check consumes that fresh fee, never the stale
        # metadata amount. If the actual borrow or its fee cannot be
        # established reliably, economics stay unresolved and execution is
        # refused; if the requoted profit no longer reaches the validated
        # floor, the state has moved — refuse.
        requote = self._requote_actual_borrow(opp, token_in, fees_pip, lender.mode, meta)
        if requote is None:
            log.debug(
                "Skipping: actual borrow / repayment fee cannot be established "
                "reliably (requote failed) — economics unresolved, refusing "
                "to sign (R3-B)"
            )
            return [None] * 4 if for_batch else None
        (requote_amount, requote_profit, loan_fee_wei,
         pre_sign_wad, validated_wad) = requote
        if requote_profit < int(arb_data["minProfit"]):
            log.debug(
                "Skipping: requoted profit %d below the validated floor %d at "
                "current state — execution-relevant state changed (R3-B)",
                requote_profit, int(arb_data["minProfit"]),
            )
            return [None] * 4 if for_batch else None
        # Preserve the validated amount/mode evidence AND the fresh requote
        # evidence together — the requote record makes the actual-borrow basis
        # visible in research/shadow and audit trails. R4-B: the fee WAD used
        # is the CURRENT collector read (pre_sign_wad); the earlier validated
        # WAD is kept separately as provenance, never silently reused.
        meta["execution_requote"] = {
            "policy": "amountIn=0 requote at current state (R3-B/R4-B)",
            "validated_amount_in_raw": meta.get("quote_amount_in_raw"),
            "validated_mode": meta.get("validated_lender_mode"),
            "amount_in_raw": requote_amount,
            "profit_wei": requote_profit,
            "loan_fee_wei": loan_fee_wei,
            "mode": int(lender.mode),
            "pre_sign_wad": pre_sign_wad,
            "validated_wad": validated_wad,
        }

        # ── Step 5d (R4-A): pre-sign price freshness. The economics were
        # priced at enrichment; at the SIGNING boundary the CURRENT oracle
        # observations decide. token_price_evidence (R3-C/R3-D) verifies the
        # source timestamp is inside the accepted freshness horizon and
        # triggers a REAL refresh through the existing oracle for a stale
        # asset; None means no reliable fresh observation — the expired or
        # missing enrichment observation is NEVER reused as current
        # evidence. The final re-check recomputes net profit AND the
        # opportunity-specific fee budget against these current values, and
        # the source/timestamp actually used are preserved in the record.
        profit_token_addr = meta.get("root_token") or token_in
        try:
            native_token_addr = get_chain(self.chain_id).wrapped_native
        except Exception:
            native_token_addr = None
        p_ev = token_price_evidence(profit_token_addr)
        n_ev = token_price_evidence(native_token_addr) if native_token_addr else None
        if not p_ev or not n_ev:
            log.debug(
                "Skipping: pre-sign price freshness evidence unavailable for "
                "profit/native tokens (expired, missing or refresh failed) — "
                "stale economics are never signed, candidate retained for "
                "revalidation (R4-A)"
            )
            return [None] * 4 if for_batch else None
        meta["final_price_evidence"] = {
            "basis": "current eligible oracle observations at the signing boundary (R4-A)",
            "profit_token": {"token": profit_token_addr,
                             "price_usd": float(p_ev["price_usd"]),
                             "source": p_ev["source"],
                             "timestamp": float(p_ev["timestamp"]),
                             "age_seconds": float(p_ev["age_seconds"])},
            "native": {"token": native_token_addr,
                       "price_usd": float(n_ev["price_usd"]),
                       "source": n_ev["source"],
                       "timestamp": float(n_ev["timestamp"]),
                       "age_seconds": float(n_ev["age_seconds"])},
        }
        fresh_prices = {"profit_token": p_ev, "native": n_ev}

        # ── Step 5b (R1 §R1-D/§R1-F): FINAL economics re-check on the EXACT
        # transaction about to be signed. Gas evidence: the Flashbots
        # simulation's measured gas when available (the exact tx), else the
        # execution-grade estimate canonical economics used. A candidate
        # whose final net moves below the configured minimum — or whose
        # expected spend exceeds its break-even budget — is NOT signed or
        # submitted. The gas LIMIT keeps its documented margin; the margin
        # is never a cost input.
        gas_units_for_cost = int(sim_result.get("gas_used") or meta.get("adversarial_gas_units") or meta.get("validated_gas_units") or 0)
        # tx["data"] may be a hex string (web3 build) or bytes — normalize to
        # bytes for the L1 fee payload.
        built_calldata = tx.get("data") or b""
        if isinstance(built_calldata, str):
            built_calldata = bytes.fromhex(built_calldata[2:] if built_calldata.startswith("0x") else built_calldata)
        ok, reason = self._final_economics_check(
            meta,
            gas_units_for_cost=gas_units_for_cost,
            calldata=built_calldata,
            approved_envelope=approved_envelope,
            loan_fee_override=loan_fee_wei,
            fresh_prices=fresh_prices,
        )
        if not ok:
            log.debug(f"Skipping: final economics re-check failed | {reason}")
            return [None] * 4 if for_batch else None
        log.debug(f"Final economics re-check passed | {reason}")

        # ── Step 5e (R5-A): LAST-MOMENT evidence-validity re-check. The price
        # observations were read before the final economics check; a check
        # (or any delay) can push an observation past the freshness horizon
        # before the signature is produced. The EXACT observations the final
        # check consumed are preserved in ``final_price_evidence`` — their
        # source timestamps are revalidated against the SAME
        # ``_PRICE_EVIDENCE_MAX_AGE_SECONDS`` horizon immediately before
        # signing. Missing, non-finite, future-dated or expired timestamps
        # refuse: the candidate is retained for pipeline revalidation and NO
        # replacement prices are fetched here — replacement observations
        # would require a fresh economics and fee-budget calculation, not a
        # silent swap under an already-computed decision. Enrichment-time
        # prices are never resurrected as current evidence.
        stale_reason = self._sign_evidence_stale_reason(meta)
        if stale_reason:
            log.debug("Skipping: %s", stale_reason)
            return [None] * 4 if for_batch else None

        # ── Step 6: Sign (signer enforces switch/chain/custody) ───────────────
        raw_tx = sign_transaction(self.w3, tx, chain_id=self.chain_id)

        # ── Step 7: Relay (relay enforces switch/chain/provenance) ────────────
        log.info(
            f"Executing arb | lender={lender.lender_name} mode={lender.mode} "
            f"amount={amount_in} profit_wei={profit_wei} "
            f"gas_usd=${gas_cost_usd:.3f} hops={hop_count}"
        )

        result: RelayResult = relay_transaction(
            w3=self.w3,
            raw_tx=raw_tx,
            expected_chain_id=self.chain_id,
            target_tx=sim_result.get("target_raw_tx", b"") or b"",
            target_block=sim_result.get("target_block") or opp.block_number + 1,
            use_flashbots = self.use_flashbots
        )

        # ── Step 8: Receipt (direct only) — DSS-WO-ENG-018 WS-E ──────────────
        # Relay acceptance is distinguishable from inclusion: only a DIRECT
        # submission gets a receipt, and only receipt status 1 with a DONE
        # event is outcome="confirmed". Flashbots bundle acceptance alone is
        # outcome="submitted" with success=False — never reported as executed
        # before inclusion is confirmed. Actual gross profit comes from the
        # DONE event; the builder tip (WETH-profit path only) and the actual
        # gas expenditure (gasUsed × effectiveGasPrice) are separated from it
        # for owner/operator net PnL.
        receipt = None
        outcome = ""
        evidence = {}
        if result.success and result.method == "direct":
            receipt = wait_for_receipt(self.w3, result.tx_hash, timeout=30)
            if receipt:
                status = receipt.get("status", 0)
                # DSS-WO-ENG-018-R1 §R1-E: the ACTUAL signed payload is the
                # basis for the actual L1 data fee on OP Stack chains — the
                # receipt's gasUsed × effectiveGasPrice covers L2 execution
                # only there. Arbitrum/EIP-1559 receipts are complete.
                evidence = self.extract_done_evidence(
                    receipt, builder_tip_bps, raw_signed_tx=bytes(raw_tx) if raw_tx else None,
                )
                if status == 1:
                    outcome = "confirmed"
                    log.info(
                        f"✅ Arb confirmed | tx={result.tx_hash[:16]} "
                        f"gross_wei={evidence.get('gross_amt')} tip_wei={evidence.get('builder_tip_wei')} "
                        f"gas_wei={evidence.get('gas_expenditure_native_wei')}"
                    )
                else:
                    outcome = "reverted"
                    result.success = False
                    log.warning(f"❌ Arb reverted on-chain | tx={result.tx_hash[:16]}")
            else:
                # relay accepted but no receipt within the window: inclusion
                # UNCONFIRMED — the submission is reported as such, not as
                # an executed trade.
                outcome = "submitted"
                result.success = False
        elif result.success and result.method == "flashbots":
            outcome = "submitted"
            result.success = False

        return ExecutionResult(
            success=result.success,
            tx_hash=result.tx_hash,
            method=result.method,
            lender=lender.lender_name,
            amount_in=amount_in,
            profit_wei=profit_wei,
            gas_cost_usd=gas_cost_usd,
            error=result.error,
            receipt=receipt,
            outcome=outcome,
            gross_profit_confirmed_wei=evidence.get("gross_amt"),
            done_profit_token=evidence.get("token"),
            builder_tip_paid_wei=evidence.get("builder_tip_wei"),
            gas_used=evidence.get("gas_used"),
            effective_gas_price_wei=evidence.get("effective_gas_price_wei"),
            gas_expenditure_native_wei=evidence.get("gas_expenditure_native_wei"),
            owner_net_pnl_token_wei=evidence.get("owner_net_pnl_token_wei"),
        )

    def _execute_batch(self, opps: list[Opportunity], block_number) -> ExecutionResult | None:
        # ── Step 5: Build transaction (members prepared WITHOUT signing) ─────
        calls, total_gas, total_gas_usd = build_batch_calls(self._execute, self._arb_exec, opps)
        try:
            sender = get_sender()
        except ExecutionRefused as e:
            log.error(f"Cannot execute batch: {e}")
            raise

        tx = build_execute_batch_tx(
            w3=self.w3,
            arb_exec=self._arb_exec,
            calls=calls,
            sender=sender,
            gas_units=total_gas,
        )

        # ── Step 6: Sign ──────────────────────────────────────────────────────
        raw_tx = sign_transaction(self.w3, tx, chain_id=self.chain_id)

        # ── Step 7: Relay ─────────────────────────────────────────────────────
        log.info(
            f"Batch execution |opps_count={len(opps)} lender=pool_flash_swap mode=1 "
            f"gas_usd=${total_gas_usd:.3f}"
        )

        result: RelayResult = relay_transaction(
            w3=self.w3,
            raw_tx=raw_tx,
            expected_chain_id=self.chain_id,
            target_block=block_number + 1,
            use_flashbots = self.use_flashbots
        )

        # ── Step 8: Receipt (direct only) — WS-E outcome taxonomy ────────────
        receipt = None
        batch_result = {}
        summary = None
        outcome = ""
        if result.success and result.method == "direct":
            receipt = wait_for_receipt(self.w3, result.tx_hash, timeout=30)
            if receipt:
                status = receipt.get("status", 0)
                if status == 1:
                    outcome = "confirmed"
                    batch_result = self.extract_batch_result(receipt)
                    summary = batch_result.get('summary')
                    log.info(f"✅ Batch Arb confirmed | tx={result.tx_hash[:16]} | summary: ({summary.successful} successful, {summary.failed} failed)" if summary else f"✅ Batch Arb confirmed | tx={result.tx_hash[:16]}")
                else:
                    outcome = "reverted"
                    result.success = False
                    log.warning(f"❌ Batch Arb reverted on-chain | tx={result.tx_hash[:16]}")
            else:
                outcome = "submitted"
                result.success = False
        elif result.success and result.method == "flashbots":
            outcome = "submitted"
            result.success = False
        return ExecutionResult(
            success=result.success,
            tx_hash=result.tx_hash,
            method=result.method,
            amount_in=None,
            lender="pool_flash_swap",
            profit_wei=batch_result.get("est_profit_wei") if batch_result else 0,
            profit_usd=batch_result.get("est_profit_usd") if batch_result else 0,
            gas_cost_usd=batch_result.get("gas_usd") if batch_result else total_gas_usd,
            summary=summary if batch_result else None,
            error=result.error,
            receipt=receipt,
            outcome=outcome,
        )

    def _best_amount(
        self,
        ad_tuple: tuple,
        on_chain_amount: int,
        off_chain_amount: int,
        fees_pip: list[int],
    ) -> tuple[int, int]:
        """
        Compare on-chain and off-chain optimal amounts via getProfit(),
        return (amount_in, profit_wei) for whichever is better.
        """
        results = []

        for amount in {on_chain_amount, off_chain_amount}:
            if amount <= 0:
                continue
            try:
                # Build minimal arb_data with this amount for verification
                arb_data_check = {
                    "amountIn":   amount,
                    "minProfit":  0,
                    "tokens":     [self.w3.to_checksum_address(t) for t in ad_tuple[2]],
                    "pools":      [self.w3.to_checksum_address(p) for p in ad_tuple[3]],
                    "fees":       list(ad_tuple[4]),
                    "tokenIn":    self.w3.to_checksum_address(ad_tuple[5]),
                    "mode":       0,
                }
                _, profit = self._arb_exec.functions.yieldOut(arb_data_check).call()
                if profit > 0:
                    results.append((amount, profit))
            except Exception as e:
                log.debug(f"getProfit verify failed for amount={amount}: {e}")

        if not results:
            return 0, 0

        # Pick the amount with highest verified profit
        return max(results, key=lambda x: x[1])

    def extract_done_evidence(self, receipt, builder_tip_bps: int = 0,
                              raw_signed_tx: "bytes | None" = None) -> dict:
        """Confirmed-execution evidence from a receipt (DSS-WO-ENG-018 WS-E,
        R1 §R1-E/§R1-15).

        The DONE event records the GROSS profit BEFORE the WETH builder tip
        (Exec.sol `_processProfit` emits ``DONE(tIn, profit)`` before the
        tip payment), so:
          * ``gross_amt`` is the event's raw gross profit — never presented
            as owner PnL by itself;
          * ``builder_tip_wei`` is the tip owed on the WETH-profit path only
            (gross × the SAME shared policy bps the transaction carried),
            zero on non-WETH paths the contract pays no tip for;
          * actual gas expenditure: on EIP-1559 and Arbitrum chains the
            receipt's ``gasUsed × effectiveGasPrice`` IS the complete fee
            (Arbitrum receipts include the L1 component — never added
            twice); on OP Stack chains the receipt covers L2 execution ONLY,
            so the L1 data fee over the ACTUAL signed payload is added ONCE
            via the GasPriceOracle (the payload the chain itself charges);
          * ``owner_net_pnl_token_wei = gross − tip`` in the DONE token's
            base units, with the total actual native fee expenditure reported
            separately in native wei (different denominations, never silently
            mixed) — together they reconcile the operator's received token
            profit, the builder tip and the total actual fee spend.
        """
        try:
            events = self._arb_exec.events.DONE().process_receipt(receipt)
            if not events:
                return {}
            args = events[0].args
            token = str(args.token)
            gross = int(args.amt)
            wrapped_native = (self._chain.wrapped_native or "").lower()
            tip_paid_path = bool(wrapped_native and token.lower() == wrapped_native)
            tip = (gross * int(builder_tip_bps) // 10_000) if tip_paid_path else 0
            gas_used = int(receipt.get("gasUsed", 0) or 0)
            effective_gas_price = int(receipt.get("effectiveGasPrice", 0) or 0)
            l2_expenditure = gas_used * effective_gas_price
            l1_data_fee = 0
            l1_source = "none_no_separate_l1_component"
            try:
                chain_id = int(getattr(self, "chain_id", 0) or 0)
            except (TypeError, ValueError):
                chain_id = 0
            if fee_model_for(chain_id) == FEE_MODEL_OPSTACK:
                if raw_signed_tx:
                    l1_actual = op_stack_l1_data_fee(self.w3, bytes(raw_signed_tx))
                    if l1_actual is not None:
                        l1_data_fee = int(l1_actual)
                        l1_source = "gas_price_oracle_signed_payload"
                    else:
                        l1_source = "unresolved_at_confirmation"
                        log.warning(
                            "L1 data fee could not be established at confirmation — "
                            "reported expenditure covers L2 execution only"
                        )
                else:
                    l1_source = "unresolved_no_signed_payload"
                    log.warning(
                        "OP Stack confirmation without the signed payload — "
                        "reported expenditure covers L2 execution only"
                    )
            return {
                "token": token,
                "gross_amt": gross,
                "builder_tip_wei": tip,
                "tip_paid_path": tip_paid_path,
                "gas_used": gas_used,
                "effective_gas_price_wei": effective_gas_price,
                "l2_gas_expenditure_native_wei": l2_expenditure,
                "l1_data_fee_native_wei": l1_data_fee,
                "l1_data_fee_source": l1_source,
                "gas_expenditure_native_wei": l2_expenditure + l1_data_fee,
                "owner_net_pnl_token_wei": gross - tip,
            }
        except Exception as e:
            log.error(f"Error parsing profit event: {e}")
            return {}

    def extract_profit(self, receipt):
        """Extract gross profit from transaction receipt (compat accessor —
        the gross DONE amt; see extract_done_evidence for the full WS-E
        evidence breakdown)."""
        evidence = self.extract_done_evidence(receipt)
        if evidence:
            return evidence["gross_amt"]
        return 0

    def extract_batch_result(self, receipt):
        """
        Returns a list of profits from all successful arbs in the batch.
        Each entry contains: (profit_amount, profit_token)
        """
        profits = []

        # 1. Get all DONE events emitted by ArbExec during this tx
        done_events = self._arb_exec.events.DONE().process_receipt(receipt)
        wrapped_native = self._chain.wrapped_native
        native_price = token_price(wrapped_native)
        est_profit_usd = 0
        est_profit_wei = 0
        for event in done_events:
            args = event.args
            amount_formatted = float(Web3.from_wei(args.amt, 'ether')) if args.token == wrapped_native else None
            est_profit_usd += amount_formatted * native_price
            est_profit_wei += args.amt
            profits.append({
                'profit_token': args.token,
                'amount': args.amt,           # This is the profit in wei
                'amount_formatted': amount_formatted
            })

        # 2. Get the summary from BatchResult event (optional)
        batch_event = self._arb_exec.events.BATCH().process_receipt(receipt)
        summary = None
        if batch_event:
            summary = batch_event[0].args   # successful, failed

        # Also get the gas the amount of gas consumed
        gas_used = float(receipt.get("gasUsed", 0))
        gas_price = float(receipt.get("effectiveGasPrice", 0))
        gas_usd = float(Web3.from_wei(int(gas_used * gas_price), 'ether')) * float(native_price or 0)
        return {
            'profits': profits,
            'total_successful': len(profits),
            'est_profit_usd': est_profit_usd,
            'est_profit_wei': est_profit_wei,
            'gas_usd': gas_usd,
            'summary': summary
        }

    def execution_simulation(
            self,
            arb_data,
            force_balancer,
            builder_tip,
            gas_units,
            target_block: int = None,
            target_tx: str = "") -> int:
        """
        Simulate the execution of an opportunity to get a more accurate profit estimate.
        This can be used for pre-flight checks or for post-detection refinement.

        The probe transaction is built (policy-validated) and signed through
        the SAME strengthened signer path as a live transaction, then
        simulated through the relay module's Flashbots transport.
        """
        # ── Step 5: Build transaction ─────────────────────────────────────────
        if not self.use_flashbots:
            log.warning("Simulation requested but Flashbots relay is not enabled")
            return {
                "success": False,
                "error": "Flashbots relay not enabled",
            }

        try:
            sender = get_sender()
        except ExecutionRefused as e:
            log.error(f"Cannot simulate: {e}")
            raise

        tx = build_execute_tx(
            w3=self.w3,
            arb_exec = self._arb_exec,
            arb_data=arb_data,
            force_balancer=force_balancer,
            builder_tip_bps=builder_tip,
            sender=sender,
            gas_units=gas_units,
        )

        # ── Step 6: Sign (single authoritative signer path) ──────────────────
        raw_tx = sign_transaction(self.w3, tx, chain_id=self.chain_id)

        if target_tx:
            full_tx = self.w3.eth.get_transaction(target_tx)
            target_raw_tx = serialize(full_tx)
            log.info(f"Target tx for bundle | hash={target_tx} from={full_tx['from']} to={full_tx['to']} value={full_tx['value']}")
            bundle = [
                {"signed_transaction": target_raw_tx, "hash": target_tx},
                {"signed_transaction": raw_tx},
            ]
        else:
            bundle = [{"signed_transaction": raw_tx}]

        try:
            sim = simulate_bundle(self.w3, bundle, max(target_block, self.w3.eth.block_number))
        except ExecutionRefused as e:
            log.warning(f"Simulation refused: {e}")
            return {
                "success": False,
                "error": str(e),
            }

        if sim.get("results"):
            revert_data = sim["results"][0].get("revert")
            if revert_data:
                error = decode(["string"], to_bytes(hexstr="0x" + revert_data[10:])) if len(revert_data) > 64 else revert_data
                return {
                    "success": False,
                    "error": error,
                }
            return {
                "success": True,
                "gas_used": sim["totalGasUsed"],
                "gas_fee_wei": sim["results"][0].get("gasFees", 0),
                "target_block": sim.get("blockNumber"),
                "target_raw_tx": target_raw_tx if target_tx else None,
            }
        return {
            "success": False,
            "error": "simulation returned no results",
        }
