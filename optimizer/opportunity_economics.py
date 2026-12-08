"""Attach conservative execution economics to Opportunity objects.

DSS-WO-ENG-018 + R1: this module is the canonical economics boundary. Costs
are accounted EXACTLY ONCE, in the profit token's own base units:

  * gas       — execution-grade estimate for the transaction actually being
                built (R1 §R1-D: the ADVERSARIAL measurement of the actual
                mode when present, else the validated exact-tx estimate,
                else — stamped as a heuristic — the detector figure) × the
                EXPECTED effective gas price (EIP-1559 base + priority, from
                the shared fee envelope) — never the maxFeePerGas ceiling,
                never zero;
  * L1 data fee — chain-model aware (R1 §R1-E): OP Stack chains add
                ``GasPriceOracle.l1Fee(payload)`` ONCE (the receipt covers
                L2 execution only); Arbitrum's estimate/receipt already
                include the L1 component (never added twice); an
                unestablishable L1 fee leaves economics unresolved;
  * builder tip — the SHARED policy tip (``builder_tip_bps_for``), accounted
                ONLY where the contract pays it (Exec.sol `_processProfit`
                withdraws WETH and pays ``profit × bps / 10000`` to
                ``block.coinbase``; non-WETH profits transfer whole to the
                owner);
  * flash-loan fee — mode 0 repays ``amounts[0] + feeAmounts[0]`` while the
                mode-0 ``yieldOut`` quote does NOT deduct the Balancer fee,
                so the fee is added exactly once from live
                ProtocolFeesCollector evidence with the Vault's EXACT integer
                floor arithmetic (R1 §R1-A — no floats); an unresolvable fee
                leaves economics UNRESOLVED (no assumed zero). Mode 1's
                first-pool repayment is already modelled inside the mode-1
                ``yieldOut`` (debt) and is NOT deducted again;
  * AMM fees  — already inside the gross profit (the contract quote nets
                pool fees); never subtracted again here.

WS-D: missing price, decimals or gas price make economics UNRESOLVED — the
candidate stays visible in research/shadow evidence with an explicit status,
but is never treated as execution-ready and never silently priced with a
native-token or 18-decimal assumption (a KNOWN zero-decimal token is
legitimate evidence, R1 §R1-G).

R1 §R1-G: the native-token USD valuation comes from the CURRENT price-oracle
evidence for the chain's wrapped-native asset — not from a static configured
value. An unestablishable native price leaves economics unresolved.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from config import get_chain
from tvl import token_price_evidence, token_decimals_or_none
from logger import Opportunity
from optimizer.execution_economics import ExecutionEconomics
from executor.builder import builder_tip_bps_for, fee_model_for
from execution_profile import FEE_MODEL_OPSTACK

@dataclass(frozen=True)
class EconomicsConfig:
    default_gas_units: int = 300_000
    default_gas_price_gwei: float = 0.0
    execution_buffer_bps: int = 300
    min_net_profit_usd: float = 0.0


def _mark_unresolved(opp: Opportunity, meta: dict, reason: str) -> Opportunity:
    """DSS-WO-ENG-018 WS-D: unresolved ≠ unprofitable. The candidate keeps
    its research/shadow visibility with an explicit status and is never
    treated as execution-ready — but it is NOT discarded as if its
    unprofitability had been proven."""
    meta["economics_status"] = "unresolved"
    meta["economics_unresolved_reason"] = reason
    meta["economics_profitable"] = False
    meta["execution_ready"] = False
    opp.metadata = meta
    return opp


def enrich(opp: Opportunity, *, cfg: EconomicsConfig | None = None,
           native_price_usd: "float | None" = None) -> Opportunity:
    """Attach canonical economics.

    ``native_price_usd`` (R1 §R1-G): ``None`` — the production default —
    resolves the native-token valuation from the CURRENT price-oracle
    evidence for the chain's wrapped-native asset (unresolvable → economics
    UNRESOLVED, never an assumed USD price). An explicit value is a
    documented override used only by deterministic tests; production callers
    must not pass the static configured default.
    """
    cfg = cfg or EconomicsConfig()
    meta = dict(opp.metadata or {})
    # Missing-vs-invalid (DSS-WO-ENG-017 §2): dict.get(key, default) only
    # falls back when the key is ABSENT, so an explicitly present zero or
    # negative floor/quote stays the resolved value and the non-positive
    # guard below fails closed (no economics attached → the opportunity
    # never becomes execution-ready). A NON-NUMERIC value is invalid, not
    # absent: it must not crash the whole pipeline, so it is treated the
    # same way — no economics, fail closed.
    try:
        gross_token = int(meta.get("validated_profit_floor_wei", meta.get("quote_profit_wei", opp.simulation_profit_wei or 0)))
    except (TypeError, ValueError):
        return _mark_unresolved(opp, meta, "profit evidence invalid")
    if gross_token <= 0:
        return _mark_unresolved(opp, meta, "no positive validated profit evidence")

    # ── Gas price (WS-A.6 / WS-D) ────────────────────────────────────────────
    # The EXPECTED effective gas price (base + priority) stamped from the
    # shared fee envelope. A lookup failure is stamped by the engine as
    # gas_price_unresolved — economics fail closed instead of assuming a
    # zero-cost execution. The maxFeePerGas worst-case ceiling is NEVER
    # substituted here as the ordinary expected cost.
    gas_price_wei = int(meta.get("gas_price_wei", 0))
    if meta.get("gas_price_unresolved") or gas_price_wei <= 0:
        return _mark_unresolved(
            opp, meta,
            "gas price unavailable — gas cost cannot be established (never zero-cost)",
        )

    # ── Profit-token decimals and price (WS-D / R1 §R1-G / R2 §R2-D) ──────────
    profit_token = meta.get("root_token") or (opp.tokens[0] if opp.tokens else "")
    p_decimals = token_decimals_or_none(profit_token) if profit_token else None
    # A KNOWN zero-decimal token is legitimate evidence (R1 §R1-G): only an
    # ABSENT (None) or malformed decimal count is unknown evidence.
    if p_decimals is None or p_decimals < 0:
        return _mark_unresolved(
            opp, meta,
            f"profit-token decimals unknown for {profit_token[:10]} — no assumed 18",
        )
    # R2 §R2-D: the price must be CURRENT MARKET EVIDENCE with provenance —
    # the oracle's own source+timestamp. A config-seeded value, a stale
    # cache entry (which get_price() would still serve) or an unprovenanced
    # fallback is not acceptable: economics fail closed.
    p_ev = token_price_evidence(profit_token) if profit_token else None
    if not p_ev or float(p_ev["price_usd"]) <= 0:
        return _mark_unresolved(
            opp, meta,
            f"profit-token price is not current market evidence for "
            f"{profit_token[:10]} (stale / config-seeded / missing — no "
            f"native-price assumption, R2 §R2-D)",
        )
    p_price = float(p_ev["price_usd"])
    p_price_source = str(p_ev["source"])
    p_price_timestamp = float(p_ev["timestamp"])

    # ── Native-token valuation (R1 §R1-G / R2 §R2-D) ──────────────────────────
    # CURRENT oracle evidence for the chain's wrapped-native asset — never a
    # static configured value, never a config-seeded cache entry, never a
    # stale fallback.
    try:
        chain = get_chain(int(getattr(opp, "chain_id", 0) or 0))
        weth = (chain.wrapped_native or "").lower() if chain else ""
    except Exception:
        chain, weth = None, ""
    if native_price_usd is not None:
        native_price = float(native_price_usd)
        native_price_source = "explicit_override"
        native_price_timestamp = None
    elif weth:
        n_ev = token_price_evidence(weth)
        if not n_ev or float(n_ev["price_usd"]) <= 0:
            return _mark_unresolved(
                opp, meta,
                "current native-token price unavailable — gas conversion "
                "cannot be established (no assumed USD price, R1 §R1-G; a "
                "config-seeded or stale cache value is not market evidence, "
                "R2 §R2-D)",
            )
        native_price = float(n_ev["price_usd"])
        native_price_source = f"oracle:{n_ev['source']}"
        native_price_timestamp = float(n_ev["timestamp"])
    else:
        return _mark_unresolved(opp, meta, "chain wrapped-native asset unknown — native valuation unresolved")

    # ── Gas units (WS-A.3/WS-A.4 / R1 §R1-D) ──────────────────────────────────
    # Execution-grade evidence FOR THE TRANSACTION BEING BUILT: the executor
    # uses the adversarial measurement of the actual mode for its gas LIMIT,
    # so canonical economics use the same evidence first. Detector heuristics
    # are stamped as such and are never presented as execution-grade.
    if meta.get("adversarial_gas_units"):
        gas_units = int(meta["adversarial_gas_units"])
        gas_units_source = "adversarial_simulation"
    elif meta.get("validated_gas_units"):
        gas_units = int(meta["validated_gas_units"])
        gas_units_source = "validated"
    elif meta.get("gas_units") is not None:
        gas_units = int(meta["gas_units"] or 0)
        gas_units_source = "detector_heuristic"
    else:
        return _mark_unresolved(opp, meta, "no gas-unit estimate available")

    # ── L1 data-availability fee (R1 §R1-E) ───────────────────────────────────
    # Chain-model aware: OP Stack chains add the GasPriceOracle-derived fee
    # ONCE (receipt covers L2 execution only); Arbitrum's estimate/receipt
    # already include the L1 component (never added twice); EIP-1559 chains
    # have none. An unestablishable L1 fee on a chain that HAS one leaves
    # economics unresolved.
    fee_model = fee_model_for(int(getattr(opp, "chain_id", 0) or 0))
    l1_data_fee_wei = 0
    l1_data_fee_source = "none_no_separate_l1_component"
    if fee_model == FEE_MODEL_OPSTACK:
        if meta.get("l1_data_fee_unresolved"):
            return _mark_unresolved(
                opp, meta,
                "L1 data-availability fee cannot be established (GasPriceOracle "
                "unavailable) — the complete fee is unknown, economics unresolved",
            )
        if "l1_data_fee_wei" not in meta:
            return _mark_unresolved(
                opp, meta,
                "L1 data-availability fee evidence missing for an OP Stack "
                "candidate — economics unresolved (R1 §R1-E)",
            )
        l1_data_fee_wei = int(meta["l1_data_fee_wei"] or 0)
        if l1_data_fee_wei < 0:
            return _mark_unresolved(opp, meta, "invalid L1 data-fee evidence")
        l1_data_fee_source = "gas_price_oracle_route_calldata"

    gas_native_wei = max(0, gas_units) * max(0, gas_price_wei) + max(0, l1_data_fee_wei)
    # Convert native gas cost into the profit token's own base units so it
    # can be combined with the other cost fields below, which are already
    # denominated in the profit token (not the chain's native currency).
    gas_token = int((gas_native_wei / 1e18) * native_price / max(p_price, 1e-18) * (10 ** p_decimals))

    # ── Builder tip (WS-C) ────────────────────────────────────────────────────
    # The contract pays the tip ONLY on the WETH-profit path; the tip is the
    # SAME policy bps the transaction construction carries. Accounted exactly
    # once, here in token base units (profit token == WETH → same unit).
    tip_paid_path = bool(profit_token and weth and profit_token.lower() == weth)
    tip_bps = builder_tip_bps_for(opp.competition_level)
    tip = (gross_token * tip_bps // 10_000) if tip_paid_path else 0

    # ── Flash-loan fee (WS-C / R1 §R1-A) ─────────────────────────────────────
    # Mode 0: Exec.sol repays amounts[0] + feeAmounts[0]; the mode-0
    # yieldOut quote does not deduct the Balancer fee → add it EXACTLY ONCE
    # from live ProtocolFeesCollector evidence (WAD integer) with the Vault's
    # EXACT floor arithmetic. An unresolvable fee fails closed — no assumed
    # zero fee. Mode 1: the first-pool repayment is already modelled inside
    # the mode-1 yieldOut debt — never deducted again, and no external
    # lender fee exists.
    loan = 0
    flashloan_fee_source = "none_mode1_no_external_lender"
    mode = meta.get("validated_lender_mode")
    if "flashloan_fee_token" in meta or "flashloan_fee_wei" in meta:
        loan = int(meta.get("flashloan_fee_token", meta.get("flashloan_fee_wei", 0)) or 0)
        flashloan_fee_source = "explicit_metadata"
    elif mode == 0:
        if meta.get("balancer_flash_loan_fee_unresolved"):
            return _mark_unresolved(
                opp, meta,
                "Balancer flash-loan fee unresolved — a candidate is never "
                "marked economically executable on an assumed zero fee",
            )
        fee_wad = meta.get("balancer_flash_loan_fee_wad")
        if fee_wad is None:
            return _mark_unresolved(
                opp, meta,
                "Balancer flash-loan fee not established for a mode-0 "
                "candidate — no assumed zero fee",
            )
        try:
            fee_wad = int(fee_wad)
            if fee_wad < 0:
                raise ValueError("negative fee evidence")
        except (TypeError, ValueError):
            return _mark_unresolved(opp, meta, "invalid Balancer fee evidence")
        amount_in = meta.get("quote_amount_in_raw")
        if amount_in is None or int(amount_in) <= 0:
            return _mark_unresolved(
                opp, meta,
                "borrow amount evidence missing — Balancer fee cannot be computed",
            )
        from executor.lender import balancer_flash_loan_fee_amount
        loan = balancer_flash_loan_fee_amount(int(amount_in), fee_wad)
        flashloan_fee_source = "protocol_fees_collector_wad_evidence"

    protocol = int(meta.get("protocol_cost_token", meta.get("protocol_cost_wei", 0)))
    buffer = int(meta.get("execution_buffer_token", gross_token * cfg.execution_buffer_bps // 10_000))

    # ExecutionEconomics is the single canonical "net profit" calculation
    # used everywhere else in the codebase that makes this decision
    # (execution_router.py's economics gate, the batch executor).
    #
    # ExecutionEconomics' fields are generically "native token units" per its
    # own docstring; here that unit is the profit token's base units (gas_token
    # above is gas cost already converted from native wei), not the chain's
    # native currency — constructed directly with the gas cost already in the
    # profit token's unit, because a gas_units × gas_price_wei field pair
    # would assume gas shares the unit of every other field, which is not
    # true before that conversion.
    economics = ExecutionEconomics(
        gross_profit_wei=max(0, gross_token),
        gas_cost_wei=max(0, gas_token),
        flashloan_fee_wei=max(0, loan),
        protocol_cost_wei=max(0, protocol),
        builder_tip_wei=max(0, tip),
        execution_buffer_wei=max(0, buffer),
    )
    net_token = economics.deterministic_net_wei
    token_to_usd = p_price / (10 ** p_decimals)
    opp.gas_cost_usd = gas_token * token_to_usd
    opp.net_profit_usd = net_token * token_to_usd
    opp.estimated_profit_usd = max(float(opp.estimated_profit_usd), gross_token * token_to_usd)

    meta["execution_economics"] = {
        "gross_profit_token": gross_token,
        "gas_cost_token": gas_token,
        "flashloan_fee_token": loan,
        "flashloan_fee_source": flashloan_fee_source,
        "protocol_cost_token": protocol,
        "builder_tip_token": tip,
        "builder_tip_bps": tip_bps if tip_paid_path else 0,
        "builder_tip_paid_path": tip_paid_path,
        "execution_buffer_token": buffer,
        "deterministic_net_token": net_token,
        "gas_units": gas_units,
        "gas_units_source": gas_units_source,
        "gas_price_wei": gas_price_wei,
        "gas_price_basis": "expected_effective_eip1559",
        "gas_cost_native_wei": gas_native_wei,
        # R1 §R1-E: chain fee-model evidence.
        "fee_model": fee_model,
        "l1_data_fee_wei": l1_data_fee_wei,
        "l1_data_fee_source": l1_data_fee_source,
        # R1 §R1-G + R2 §R2-D: price evidence with provenance — source and
        # timestamp of the oracle observation actually used.
        "native_price_usd": native_price,
        "native_price_source": native_price_source,
        "native_price_timestamp": native_price_timestamp,
        "profit_token_decimals": p_decimals,
        "profit_token_price_usd": p_price,
        "profit_token_price_source": p_price_source,
        "profit_token_price_timestamp": p_price_timestamp,
        "net_profit_usd": opp.net_profit_usd,
    }
    meta["economics_status"] = "resolved"
    meta["economics_profitable"] = opp.net_profit_usd >= float(cfg.min_net_profit_usd)
    opp.metadata = meta
    return opp


def enrich_many(opps: Iterable[Opportunity], *, cfg: EconomicsConfig | None = None,
                native_price_usd: "float | None" = None) -> list[Opportunity]:
    return [enrich(o, cfg=cfg, native_price_usd=native_price_usd) for o in opps]
