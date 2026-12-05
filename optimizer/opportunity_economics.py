"""Attach conservative execution economics to Opportunity objects.

DSS-WO-ENG-018: this module is the canonical economics boundary. Costs are
accounted EXACTLY ONCE, in the profit token's own base units:

  * gas       — execution-grade estimate (``validated_gas_units``) × the
                EXPECTED effective gas price (EIP-1559 base + priority, from
                the shared fee envelope) — never the maxFeePerGas ceiling,
                never zero;
  * builder tip — the SHARED policy tip (``builder_tip_bps_for``), accounted
                ONLY where the contract pays it (Exec.sol `_processProfit`
                withdraws WETH and pays ``profit × bps / 10000`` to
                ``block.coinbase``; non-WETH profits transfer whole to the
                owner);
  * flash-loan fee — mode 0 repays ``amounts[0] + feeAmounts[0]`` while the
                mode-0 ``yieldOut`` quote does NOT deduct the Balancer fee,
                so the fee is added exactly once from live Vault evidence;
                an unresolvable fee leaves economics UNRESOLVED (no assumed
                zero). Mode 1's first-pool repayment is already modelled
                inside the mode-1 ``yieldOut`` (debt) and is NOT deducted
                again;
  * AMM fees  — already inside the gross profit (the contract quote nets
                pool fees); never subtracted again here.

WS-D: missing price, decimals or gas price make economics UNRESOLVED — the
candidate stays visible in research/shadow evidence with an explicit status,
but is never treated as execution-ready and never silently priced with a
native-token or 18-decimal assumption.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from config import NATIVE_PRICE_USD, get_chain
from tvl import token_price, token_decimals_or_none
from logger import Opportunity
from optimizer.execution_economics import ExecutionEconomics
from executor.builder import builder_tip_bps_for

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
           native_price_usd: float = NATIVE_PRICE_USD) -> Opportunity:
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

    # ── Profit-token decimals and price (WS-D) ───────────────────────────────
    profit_token = meta.get("root_token") or (opp.tokens[0] if opp.tokens else "")
    p_decimals = token_decimals_or_none(profit_token) if profit_token else None
    if not p_decimals or p_decimals <= 0:
        return _mark_unresolved(
            opp, meta,
            f"profit-token decimals unknown for {profit_token[:10]} — no assumed 18",
        )
    p_price = token_price(profit_token)
    if not p_price or p_price <= 0:
        return _mark_unresolved(
            opp, meta,
            f"profit-token price unknown for {profit_token[:10]} — no native-price assumption",
        )

    # ── Gas units (WS-A.3/WS-A.4) ─────────────────────────────────────────────
    # Execution-grade evidence first: the validator's estimate_gas of the
    # exact transaction at the VALIDATED lender mode (or the adversarial
    # measurement of that same mode). Detector heuristics are stamped as
    # such and are never presented as execution-grade estimates.
    gas_units_source = "validated"
    if "validated_gas_units" in meta:
        gas_units = int(meta["validated_gas_units"] or 0)
    elif meta.get("gas_units") is not None:
        gas_units = int(meta["gas_units"] or 0)
        gas_units_source = "detector_heuristic"
    else:
        return _mark_unresolved(opp, meta, "no gas-unit estimate available")

    gas_native_wei = max(0, gas_units) * max(0, gas_price_wei)
    # Convert native gas cost into the profit token's own base units so it
    # can be combined with the other cost fields below, which are already
    # denominated in the profit token (not the chain's native currency).
    gas_token = int((gas_native_wei / 1e18) * native_price_usd / max(p_price, 1e-18) * (10 ** p_decimals))

    # ── Builder tip (WS-C) ────────────────────────────────────────────────────
    # The contract pays the tip ONLY on the WETH-profit path; the tip is the
    # SAME policy bps the transaction construction carries. Accounted exactly
    # once, here in token base units (profit token == WETH → same unit).
    try:
        chain = get_chain(int(getattr(opp, "chain_id", 0) or 0))
        weth = (chain.wrapped_native or "").lower() if chain else ""
    except Exception:
        weth = ""
    tip_paid_path = bool(profit_token and weth and profit_token.lower() == weth)
    tip_bps = builder_tip_bps_for(opp.competition_level)
    tip = (gross_token * tip_bps // 10_000) if tip_paid_path else 0

    # ── Flash-loan fee (WS-C) ────────────────────────────────────────────────
    # Mode 0: Exec.sol repays amounts[0] + feeAmounts[0]; the mode-0
    # yieldOut quote does not deduct the Balancer fee → add it EXACTLY ONCE
    # from live Vault evidence (stamped by the engine). An unresolvable fee
    # fails closed — no assumed zero fee. Mode 1: the first-pool repayment
    # is already modelled inside the mode-1 yieldOut debt — never deducted
    # again, and no external lender fee exists.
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
        pct_raw = meta.get("balancer_flash_loan_fee_pct")
        if pct_raw is None:
            return _mark_unresolved(
                opp, meta,
                "Balancer flash-loan fee not established for a mode-0 "
                "candidate — no assumed zero fee",
            )
        try:
            fee_pct = float(pct_raw)
            if fee_pct < 0:
                raise ValueError("negative fee percentage evidence")
        except (TypeError, ValueError):
            return _mark_unresolved(opp, meta, "invalid Balancer fee evidence")
        amount_in = meta.get("quote_amount_in_raw")
        if amount_in is None or int(amount_in) <= 0:
            return _mark_unresolved(
                opp, meta,
                "borrow amount evidence missing — Balancer fee cannot be computed",
            )
        loan = int(int(amount_in) * fee_pct)
        flashloan_fee_source = "vault_fee_evidence"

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
        "profit_token_decimals": p_decimals,
        "profit_token_price_usd": p_price,
        "net_profit_usd": opp.net_profit_usd,
    }
    meta["economics_status"] = "resolved"
    meta["economics_profitable"] = opp.net_profit_usd >= float(cfg.min_net_profit_usd)
    opp.metadata = meta
    return opp


def enrich_many(opps: Iterable[Opportunity], *, cfg: EconomicsConfig | None = None,
                native_price_usd: float = NATIVE_PRICE_USD) -> list[Opportunity]:
    return [enrich(o, cfg=cfg, native_price_usd=native_price_usd) for o in opps]
