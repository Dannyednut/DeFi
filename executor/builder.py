"""
executor/builder.py
===================
Builds the ArbData struct and raw transaction for ArbExec.swap(), and
enforces the transaction policy at the construction boundary
(DSS-WO-ENG-015 R4).

ArbData struct field order (must match Solidity):
  tokens      address[]
  pools       address[]
  amountIn    uint256
  tokenIn     address
  fees        uint24[]
  minProfit   uint256
  mode        uint8

Two paths:
  2-pool: use sorted ArbData returned by getProfit() — already optimal
  3+ pool: build ArbData from Opportunity fields + off-chain optimal amount

Transaction policy (both build paths — single AND batch — pass the SAME
validation; batch execution is not a weaker alternative):

  * expected chain identity (tx chainId == configured chain);
  * the recipient is EXACTLY the chain's configured arbitrage execution
    contract (``ChainConfig.arb_exec_address`` — the chain-specific
    authority); no arbitrary recipient and no contract deployment;
  * ZERO native-token value for the current arbitrage execution path
    (flash-loan funded) — any unexpected native value is refused;
  * gas within the chain's fee-policy ceiling;
  * valid EIP-1559 or legacy fee parameters (never both, integers,
    priority ≤ max fee) within the chain's per-gas ceilings;
  * worst-case monetary exposure (gas × fee price) within the chain's
    per-transaction ceiling — a gas-unit cap is not a monetary cap;
  * no transaction access list (out of policy at this boundary);
  * fail closed on a missing execution profile, a missing chain-specific
    fee policy or a missing configured recipient — no permissive default
    is ever invented for an unreviewed chain.
"""
from __future__ import annotations

from typing import NamedTuple

from web3 import Web3
from eth_abi import encode
from eth_abi.packed import encode_packed
from eth_utils import keccak
import time

from config import (
    DEFAULT_GAS_UNITS, GAS_MULTIPLIER, ARB_EXEC_ABI, NATIVE_PRICE_USD,
    get_chain,
)
from execution_profile import (
    profile_for, fee_policy_for, fee_model_for,
    FEE_MODEL_EIP1559, FEE_MODEL_OPSTACK, FEE_MODEL_ARBITRUM, FEE_MODEL_ZKSYNC,
)
from tvl import token_price
from log import get_logger
from .chain_execution import profile_for as _profile_for_reexport  # noqa: F401  (compat re-export)
from .errors import ExecutionRefused
from .audit import sanitize_error
from utils.web3_compat import encode_call

log = get_logger("executor.builder")

# Minimum profit in USD before we bother signing and submitting
MIN_EXECUTION_PROFIT_USD = 0.0

# EIP-1559 base fee multiplier — pays 120% of current base fee as ceiling
BASE_FEE_MULTIPLIER = 1.2

# DSS-WO-ENG-018 WS-C: the ONE builder-tip policy. The executor used to keep
# this map privately; canonical economics must price the SAME tip the
# transaction will pay (Exec.sol pays it ONLY on the WETH-profit path —
# _processProfit withdraws WETH and pays profit × builderFeeBps / 10000 to
# block.coinbase; non-WETH profits transfer whole to the owner). The
# competition percentages themselves are UNCHANGED (10%/20%/30% — any change
# requires Coordinator approval); ENG-018 only makes their economic cost
# visible in net profitability.
BUILDER_TIP_BPS_BY_COMPETITION = {"low": 1000, "medium": 2000, "high": 3000}
DEFAULT_BUILDER_TIP_BPS = 1000


def builder_tip_bps_for(competition_level: object) -> int:
    """Builder tip in basis points for an opportunity's competition level.

    The same policy the executor applies at construction time — economics and
    transaction must agree on the tip (DSS-WO-ENG-018 WS-C)."""
    level = str(getattr(competition_level, "value", competition_level) or "").lower()
    return BUILDER_TIP_BPS_BY_COMPETITION.get(level, DEFAULT_BUILDER_TIP_BPS)


# DSS-WO-ENG-018 WS-A.6: conservative priority-fee floor used ONLY when the
# RPC's eth_maxPriorityFeePerGas lookup fails — never zero (a zero priority
# tip must not silently become the expected fee basis). DSS-WO-ENG-018-R1
# §R1-F: the floor is CLAMPED to the chain's configured priority-fee ceiling
# (execution_profile.fee_policy_for) before use — a fallback that would make
# a Base or Arbitrum transaction fail policy validation is not a useful
# fallback; on such chains the chain-appropriate reviewed cap is used
# instead. Documented instead of invented-in-silence.
PRIORITY_FEE_FLOOR_WEI = Web3.to_wei(2, "gwei")


class FeeEnvelope(NamedTuple):
    """EIP-1559 fee envelope with the expected/worst-case distinction made
    explicit (DSS-WO-ENG-018 WS-A.6):

    * ``effective_gas_price_wei`` — the defensible CURRENT expected
      expenditure price (base fee + priority fee); canonical economics use
      THIS as the ordinary gas-price estimate.
    * ``max_fee_per_gas_wei`` — the worst-case exposure ceiling sent as
      ``maxFeePerGas``; it is a bound, not the ordinary expected cost, and is
      never substituted into expected economics without reason.

    This is the PER-GAS basis only. Chain-specific L1 data-availability fees
    (OP Stack) are opportunity-specific payload costs handled by
    :func:`estimate_l1_data_fee` (R1 §R1-E) — never folded in here.
    """
    base_fee_wei: int
    priority_fee_wei: int
    effective_gas_price_wei: int
    max_fee_per_gas_wei: int


def estimate_fee_envelope(w3: Web3) -> FeeEnvelope | None:
    """Resolve the current EIP-1559 fee envelope, or ``None`` when no
    defensible fee basis exists.

    A total failure (no base fee AND no legacy gas price) returns ``None`` —
    callers must fail closed (gas economics UNRESOLVED, no transaction
    built), never treat gas as free. A priority-fee lookup failure alone
    falls back to the documented floor CLAMPED to the chain's configured
    priority-fee ceiling (R1 §R1-F) so the expected price stays defensible,
    non-zero and policy-valid. Chains without a reviewed fee policy return
    ``None`` (fail closed).
    """
    try:
        latest = w3.eth.get_block("latest")
        base_fee = latest.get("baseFeePerGas")
        if base_fee is None:
            base_fee = w3.eth.gas_price
        base_fee = int(base_fee)
        if base_fee <= 0:
            return None
    except Exception:
        return None
    try:
        chain_id = int(w3.eth.chain_id)
        profile = profile_for(chain_id)
        policy = fee_policy_for(chain_id)
        if profile.chain_id == 324:
            priority_fee = 0
        else:
            try:
                priority_fee = int(w3.eth.max_priority_fee)
            except Exception:
                # R1 §R1-F: chain-appropriate documented fallback — the
                # generic floor, clamped to the chain's reviewed ceiling, so
                # the fallback can never violate the chain's own policy
                # validation (e.g. Base/Arbitrum low-cap chains).
                priority_fee = min(int(PRIORITY_FEE_FLOOR_WEI), int(policy.max_priority_fee_wei))
    except Exception:
        return None
    if priority_fee < 0:
        priority_fee = 0
    return FeeEnvelope(
        base_fee_wei=base_fee,
        priority_fee_wei=priority_fee,
        effective_gas_price_wei=base_fee + priority_fee,
        max_fee_per_gas_wei=int(base_fee * BASE_FEE_MULTIPLIER) + priority_fee,
    )


# ── Transaction policy (the construction boundary) ──────────────────────────

# ── Chain-specific L1 data-availability fees (DSS-WO-ENG-018-R1 §R1-E) ──────
#
# Fee models (execution_profile.fee_model_for):
#   * eip1559 (Ethereum/BSC/Polygon/Sepolia) — receipt gasUsed ×
#     effectiveGasPrice IS the complete fee; no separate L1 component.
#   * zksync (324) — bespoke pubdata pricing inside the fee; documented
#     approximation (see the delivery report's remaining-fee-models list).
#   * opstack_l1_data_fee (Base 8453, OP Stack Ecotone+) — the L1 data fee is
#     charged SEPARATELY from L2 execution gas: receipt gasUsed /
#     effectiveGasPrice cover L2 execution ONLY. Preflight economics add
#     ``GasPriceOracle.l1Fee(payload)`` once; confirmation accounting adds the
#     l1Fee over the ACTUAL signed payload once. Never both a model estimate
#     and an oracle add within the same stage.
#   * arbitrum_l1_included (Nitro 42161) — eth_estimateGas and receipt
#     gasUsed ALREADY include the L1 data component (paid at the combined
#     effectiveGasPrice). ``NodeInterface.gasEstimateComponents()`` is used
#     ONLY as reconciliation evidence that the estimate really contains the
#     L1 component; the component is NEVER added a second time.

OP_STACK_GAS_PRICE_ORACLE = "0x42000000000000000000000000000000000075F5"
ARBITRUM_NODE_INTERFACE = "0x00000000000000000000000000000000000000c8"

_GAS_PRICE_ORACLE_ABI = [
    {
        "name": "l1Fee",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "_data", "type": "bytes"}],
        "outputs": [{"name": "", "type": "uint256"}],
    }
]

_NODE_INTERFACE_ABI = [
    {
        "name": "gasEstimateComponents",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "data", "type": "bytes"},
        ],
        "outputs": [
            {"name": "gasEstimate", "type": "uint64"},
            {"name": "gasEstimateForL1", "type": "uint64"},
            {"name": "l1BaseFeeWei", "type": "uint256"},
            {"name": "l1PremiumWei", "type": "uint256"},
        ],
    }
]

# Signed-transaction envelope allowance for OP Stack preflight L1 estimates:
# the EIP-1559 RLP header/fields plus the 65-byte ECDSA signature, over and
# above the swap calldata — ~100 bytes, overwhelmingly non-zero. The
# preflight estimate covers calldata + this allowance so the approved basis
# includes the real charge; the break-even constraint (R1 §R1-F) bounds any
# residual drift, and confirmation accounting uses the ACTUAL signed payload.
SIGNED_TX_ENVELOPE_ALLOWANCE_BYTES = 100


def op_stack_l1_data_fee(w3: Web3, payload: bytes) -> int | None:
    """Exact L1 data-availability fee (wei) for ``payload`` via the OP Stack
    GasPriceOracle predeploy — the interface appropriate to the ACTIVE
    upgrade, because the predeploy itself implements the current
    Ecotone/Interop math (L1 base fee + blob fee + scalars). ``None`` when
    the oracle cannot be read: the complete fee cannot be established and
    economics must stay unresolved (R1 §R1-E)."""
    try:
        oracle = w3.eth.contract(
            address=Web3.to_checksum_address(OP_STACK_GAS_PRICE_ORACLE),
            abi=_GAS_PRICE_ORACLE_ABI,
        )
        raw = int(oracle.functions.l1Fee(bytes(payload)).call())
        return raw if raw >= 0 else None
    except Exception as e:
        log.debug(f"OP Stack L1 data fee lookup failed: {e}")
        return None


def arbitrum_l1_fee_components(w3: Web3, to: str, calldata: bytes) -> "dict | None":
    """Arbitrum Nitro L1/L2 fee decomposition via NodeInterface.

    Returns ``{gas_estimate, gas_estimate_for_l1, l1_base_fee_wei,
    l1_premium_wei, l1_component_wei}`` where
    ``l1_component_wei = gasEstimateForL1 × (l1BaseFeeWei + l1PremiumWei)``
    per the NodeInterface semantics, or ``None`` when the precompile cannot
    be read. EVIDENCE ONLY: the configured RPC's ``eth_estimateGas`` and
    receipt ``gasUsed`` already include this component, so callers must
    never add it a second time (R1 §R1-E)."""
    try:
        node = w3.eth.contract(
            address=Web3.to_checksum_address(ARBITRUM_NODE_INTERFACE),
            abi=_NODE_INTERFACE_ABI,
        )
        gas_estimate, gas_for_l1, l1_base_fee, l1_premium = (
            node.functions.gasEstimateComponents(
                Web3.to_checksum_address(to), bytes(calldata)
            ).call()
        )
        gas_for_l1 = int(gas_for_l1)
        return {
            "gas_estimate": int(gas_estimate),
            "gas_estimate_for_l1": gas_for_l1,
            "l1_base_fee_wei": int(l1_base_fee),
            "l1_premium_wei": int(l1_premium),
            "l1_component_wei": gas_for_l1 * (int(l1_base_fee) + int(l1_premium)),
        }
    except Exception as e:
        log.debug(f"Arbitrum gasEstimateComponents lookup failed: {e}")
        return None


def estimate_l1_data_fee(w3: Web3, chain_id: int, payload: bytes) -> int | None:
    """Chain-aware L1 data-availability fee (wei) for ``payload``.

    * OP Stack chains: ``GasPriceOracle.l1Fee(payload)`` — added ONCE in
      preflight economics and ONCE in confirmation accounting (each stage
      separately, per the fee model above).
    * Arbitrum: estimate/receipt already include the component, so this
      returns 0 (the NodeInterface decomposition is separate reconciliation
      evidence — see :func:`arbitrum_l1_fee_components`).
    * Other reviewed chains: 0 — no separate L1 component exists.

    ``None`` = the fee cannot be established on a chain whose model has an
    L1 component → callers leave economics unresolved (fail closed).
    """
    model = fee_model_for(int(chain_id))
    if model == FEE_MODEL_OPSTACK:
        return op_stack_l1_data_fee(w3, bytes(payload))
    if model in (FEE_MODEL_ARBITRUM, FEE_MODEL_EIP1559, FEE_MODEL_ZKSYNC):
        return 0
    return None


def _uint_field(value: object, name: str) -> int:
    """Strict unsigned-integer field parsing: reject bools, floats, strings
    and anything negative — fail closed on malformed inputs."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ExecutionRefused(
            f"malformed transaction field {name}: expected integer wei, "
            f"got {type(value).__name__}"
        )
    if value < 0:
        raise ExecutionRefused(f"negative transaction field {name}")
    return value


def expected_recipient(chain_id: int) -> str:
    """The authoritative transaction recipient for a chain: the chain-
    specific ``ChainConfig.arb_exec_address``.

    Fail closed when the chain is unconfigured or has no arbitrage
    execution contract address — there is no default recipient.
    """
    try:
        chain = get_chain(int(chain_id))
    except Exception as exc:
        raise ExecutionRefused(
            f"chain {int(chain_id)} is not configured — failing closed "
            f"({sanitize_error(exc)})"
        ) from None
    address = (chain.arb_exec_address or "").strip()
    if not address:
        raise ExecutionRefused(
            f"chain {int(chain_id)} has no arb_exec_address configured — "
            "failing closed (production execution stays disabled until an "
            "address is configured)"
        )
    return address.lower()


def validate_transaction_policy(tx: dict, *, chain_id: int) -> dict:
    """Enforce the full transaction policy on an UNSIGNED transaction.
    Returns the tx unchanged if safe; every violation raises
    ``ExecutionRefused``.

    BOTH transaction-construction paths (build_execute_tx and
    build_execute_batch_tx) run their result through this validator, so a
    batch transaction cannot bypass any check that a single transaction
    passes (DSS-WO-ENG-015 R4 §2.5).
    """
    chain_id = int(chain_id)

    # Fail closed on a missing execution profile or fee policy: a chain
    # without reviewed limits cannot execute.
    try:
        profile_for(chain_id)
        policy = fee_policy_for(chain_id)
    except ValueError as exc:
        raise ExecutionRefused(sanitize_error(exc)) from None

    # Expected chain identity.
    tx_chain = tx.get("chainId")
    if tx_chain is None:
        raise ExecutionRefused("transaction carries no chainId")
    if int(tx_chain) != chain_id:
        raise ExecutionRefused(
            f"transaction chainId {tx_chain} != configured chain {chain_id}"
        )

    # Recipient: exactly the configured arbitrage execution contract.
    to = tx.get("to")
    if not to or not str(to).strip():
        raise ExecutionRefused(
            "contract deployment rejected: arbitrage transactions must "
            "target the configured execution contract"
        )
    authority = expected_recipient(chain_id)
    if str(to).strip().lower() != authority:
        raise ExecutionRefused(
            f"recipient {str(to).strip().lower()} is not the configured "
            f"arbitrage execution contract {authority} — refusing (no "
            "arbitrary recipients, no deployments)"
        )

    # Zero native-token value for the current arbitrage execution path.
    value = _uint_field(tx.get("value", 0), "value")
    if value > policy.max_tx_value_wei:
        raise ExecutionRefused(
            f"transaction carries {value} wei of native value; the current "
            "arbitrage execution path is flash-loan funded and must carry "
            f"at most {policy.max_tx_value_wei} — refusing unexpected "
            "native value"
        )

    # Gas limit within the chain's ceiling.
    gas = _uint_field(tx.get("gas"), "gas")
    if gas <= 0 or gas > policy.max_gas_units:
        raise ExecutionRefused(
            f"gas limit {gas} outside the permitted range for chain "
            f"{chain_id} (1, {policy.max_gas_units}]"
        )

    # Fee parameters: exactly one envelope, integers, within the chain's
    # per-gas ceilings, priority ≤ max fee.
    has_1559 = tx.get("maxFeePerGas") is not None
    has_legacy = tx.get("gasPrice") is not None
    if has_1559 and has_legacy:
        raise ExecutionRefused(
            "malformed fee inputs: transaction carries both EIP-1559 "
            "(maxFeePerGas) and legacy (gasPrice) fee fields"
        )
    if has_1559:
        price = _uint_field(tx["maxFeePerGas"], "maxFeePerGas")
        if price > policy.max_fee_per_gas_wei:
            raise ExecutionRefused(
                f"maxFeePerGas {price} wei/gas exceeds the chain "
                f"{chain_id} cap {policy.max_fee_per_gas_wei} wei/gas"
            )
        prio = tx.get("maxPriorityFeePerGas")
        if prio is not None:
            prio = _uint_field(prio, "maxPriorityFeePerGas")
            if prio > price:
                raise ExecutionRefused(
                    "malformed fee inputs: maxPriorityFeePerGas exceeds "
                    "maxFeePerGas"
                )
            if prio > policy.max_priority_fee_wei:
                raise ExecutionRefused(
                    f"maxPriorityFeePerGas {prio} wei/gas exceeds the "
                    f"chain {chain_id} cap {policy.max_priority_fee_wei} "
                    "wei/gas"
                )
    elif has_legacy:
        price = _uint_field(tx["gasPrice"], "gasPrice")
        if price > policy.max_fee_per_gas_wei:
            raise ExecutionRefused(
                f"gasPrice {price} wei/gas exceeds the chain {chain_id} "
                f"cap {policy.max_fee_per_gas_wei} wei/gas"
            )
    else:
        raise ExecutionRefused(
            "missing fee input: transaction has neither maxFeePerGas "
            "(EIP-1559) nor gasPrice (legacy) — refusing to bound or sign"
        )

    # Monetary fee exposure: the worst-case expenditure of ONE transaction
    # is gas × fee price — a gas-unit cap is not a monetary cap.
    expenditure = gas * price
    if expenditure > policy.max_tx_fee_wei:
        raise ExecutionRefused(
            f"maximum fee expenditure {expenditure} wei (gas × fee price) "
            f"exceeds the chain {chain_id} cap {policy.max_tx_fee_wei} wei"
        )

    # Access lists are out of policy at this boundary: absent/None/empty
    # list accepted, anything else malformed or refused.
    access_list = tx.get("accessList")
    if access_list is not None and not isinstance(access_list, list):
        raise ExecutionRefused(
            "malformed accessList: expected a list — every non-list value "
            "is rejected"
        )
    if access_list:
        raise ExecutionRefused(
            "access lists are not supported at this execution boundary: "
            "the transaction policy rejects any supplied accessList "
            "(fail closed)"
        )

    return tx


def build_arb_data(
    ad_tuple: tuple | None,
    opp_tokens: list[str],
    opp_pools: list[str],
    opp_fees_pip: list[int],
    amount_in: int,
    token_in: str,
    mode: int,
    min_profit: int = 0,
) -> dict:
    """
    Build the ArbData dict for ArbExec.swap().

    If ad_tuple is provided (from getProfit return), use its sorted fields
    directly. Otherwise build from the raw opportunity fields.

    Args:
        ad_tuple:      ArbData tuple from getProfit() — (tokens, pools, amountIn,
                       tokenIn, fees, minProfit, mode). None for 3+ pools.
        opp_tokens:    Raw token path from Opportunity (fallback if no ad_tuple).
        opp_pools:     Raw pool path from Opportunity (fallback).
        opp_fees_pip:  Fees in pip format (fallback).
        amount_in:     Optimal borrow amount (may override ad_tuple.amountIn).
        token_in:      Token being borrowed.
        mode:          0 = external flash loan, 1 = pool flash swap.
        min_profit:    Minimum profit in tokenIn wei to accept.

    Returns:
        ArbData dict ready for ArbExec.swap().
    """
    w3_cs = Web3.to_checksum_address

    if ad_tuple is not None:
        # Use sorted fields from getProfit — most accurate
        tokens     = [w3_cs(t) for t in ad_tuple[2]]
        pools      = [w3_cs(p) for p in ad_tuple[3]]
        # Use off-chain optimal if it improves on the on-chain amount
        arb_amount = int(amount_in) if amount_in > 0 else int(ad_tuple[0])
        token_in_  = w3_cs(ad_tuple[5])
        fees       = list(ad_tuple[4])
        mode_      = mode  # executor-determined mode overrides

    else:
        # 3+ pool path — build from raw opportunity fields
        tokens     = [w3_cs(t) for t in opp_tokens]
        pools      = [w3_cs(p) for p in opp_pools]
        arb_amount = int(amount_in)
        token_in_  = w3_cs(token_in)
        fees       = list(opp_fees_pip)
        mode_      = mode

    ad_tuple =  {
        "amountIn":   arb_amount,
        "minProfit":  min_profit,
        "tokens":     tokens,
        "pools":      pools,
        "fees":       fees,
        "tokenIn":    token_in_,
        "mode":       mode_,
    }
    # ad_tuple =  (
    #     int(arb_amount),
    #     min_profit,
    #     list(tokens),
    #     list(pools),
    #     list(fees),
    #     token_in_,
    #     mode_,
    # )
    return ad_tuple


def build_execute_tx(
    w3: Web3,
    arb_exec,
    arb_data: dict,
    force_balancer: bool,
    builder_tip_bps: int,
    sender: str,
    gas_units: int = DEFAULT_GAS_UNITS,
    *,
    fee_envelope: "FeeEnvelope | None" = None,
    fee_budget_wei: "int | None" = None,
    l1_data_fee_wei: int = 0,
    valid_until_block: "int | None" = None,
) -> dict:
    """
    Build the raw EIP-1559 transaction dict for ArbExec.swap().

    Args:
        w3:               Web3 instance.
        arb_exec:         ArbExec contract.
        arb_data:         ArbData dict from build_arb_data().
        force_balancer:   Pass True to force Balancer flash loan.
        builder_tip_bps:  Builder tip in basis points (1% = 100 bps).
        sender:           EOA address (from private key).
        gas_units:        Gas limit estimate (the margined permitted limit).
        fee_envelope:     The fee basis CANONICAL ECONOMICS were computed
                          against (R1 §R1-F). When provided it is used
                          verbatim — construction and approval share ONE
                          envelope, so the signed transaction can never
                          target a higher expected effective price than the
                          opportunity was approved at. When omitted, a fresh
                          envelope is estimated and the caller MUST recompute
                          economics against it before signing.
        fee_budget_wei:   The opportunity's remaining profit budget in native
                          wei (approved net profit above the configured
                          minimum, converted at the enrichment's evidence).
                          R1 §R1-F break-even constraint: the signed
                          envelope's worst-case spend
                          (gas_limit × maxFeePerGas + L1 data fee) may never
                          exceed it — maxFeePerGas is clamped, and a basis
                          that cannot even cover the EXPECTED price is
                          refused outright.
        l1_data_fee_wei:  The L1 data-availability fee reserved for this
                          transaction (OP Stack chains; R1 §R1-E) — part of
                          the same break-even budget.

    Returns:
        Unsigned transaction dict ready for signing.

    DSS-WO-ENG-018 WS-A.6: ``maxFeePerGas`` stays the worst-case exposure
    ceiling, and the envelope's ``effective_gas_price_wei`` (base + priority)
    is what canonical economics use as the EXPECTED price. A missing fee
    basis or a budget-impossible basis raises ``ExecutionRefused`` (fail
    closed).
    """
    envelope = fee_envelope if fee_envelope is not None else estimate_fee_envelope(w3)
    if envelope is None:
        raise ExecutionRefused(
            "fee envelope unavailable: no base fee and no legacy gas price "
            "could be resolved — refusing to build a transaction without a "
            "defensible fee basis (DSS-WO-ENG-018 WS-A)"
        )
    base_fee = envelope.base_fee_wei
    priority_fee = envelope.priority_fee_wei
    max_fee = envelope.max_fee_per_gas_wei

    # R1 §R1-F: the opportunity-specific break-even constraint. The SIGNED
    # envelope cannot spend more than the remaining profit budget under the
    # permitted (margined) transaction gas limit:
    #   gas_limit × maxFeePerGas + L1 data fee ≤ fee_budget_wei
    if fee_budget_wei is not None and int(fee_budget_wei) >= 0 and int(gas_units) > 0:
        budget_for_gas = int(fee_budget_wei) - max(0, int(l1_data_fee_wei))
        affordable_max_fee = budget_for_gas // int(gas_units)
        if affordable_max_fee < envelope.effective_gas_price_wei:
            raise ExecutionRefused(
                "break-even constraint violated: the approved profit budget "
                f"({fee_budget_wei} wei) cannot cover the expected fee basis "
                f"({envelope.effective_gas_price_wei} wei/gas × {gas_units} gas "
                f"+ L1 {l1_data_fee_wei} wei) — refusing to build (R1 §R1-F)"
            )
        max_fee = min(max_fee, affordable_max_fee)

    # DSS-WO-ENG-018-R3 §R3-E: the validUntil window comes from the
    # VALIDATED context (the executor passes validation_block + 1 — the
    # validator's own window), never silently from a fresher head: a newer
    # block must not extend the lifetime of a validation performed against
    # older state. When no validated context is supplied the builder falls
    # back to the next head — the executor's R3-E gate refuses to build at
    # all without one.
    if valid_until_block is None:
        try:
            latest = w3.eth.get_block("latest")
            block_number = latest.get("number", w3.eth.block_number) + 1
        except Exception:
            block_number = w3.eth.block_number + 1
    else:
        block_number = int(valid_until_block)

    # The authoritative Exec contract (Dannyednut/EVM @ 898fe82f) exposes a
    # single swap entrypoint; the retired variant's swapFast was removed.
    tx = arb_exec.functions.swap(
        arb_data,
        force_balancer,
        int(builder_tip_bps),
        block_number
    ).build_transaction({
        "from":                 Web3.to_checksum_address(sender),
        "gas":                  int(gas_units),
        "maxFeePerGas":         max_fee,
        "maxPriorityFeePerGas": priority_fee,
        "nonce":                w3.eth.get_transaction_count(
                                    Web3.to_checksum_address(sender), "pending"
                                ),
        "chainId":              w3.eth.chain_id,
        "value":                0,
    })

    # Full transaction policy at the construction boundary — the same
    # validator the batch path runs (no weaker alternative).
    validate_transaction_policy(tx, chain_id=int(w3.eth.chain_id))
    return tx

def build_execute_batch_tx(
    w3: Web3,
    arb_exec,
    calls: list,
    sender: str,
    gas_units: int = DEFAULT_GAS_UNITS,
) -> dict:
    """
    Build the raw EIP-1559 transaction dict for ArbExec.multiCall().

    Args:
        w3:               Web3 instance.
        arb_exec:         ArbExec contract.
        calls:            Calls list from build_batch_calls().
        sender:           EOA address (from private key).
        gas_units:        Gas limit estimate.

    Returns:
        Unsigned transaction dict ready for signing.
    """
    # EIP-1559 gas pricing
    latest = w3.eth.get_block("latest")
    base_fee = latest.get("baseFeePerGas", w3.eth.gas_price)
    # try:
    #     priority_fee = w3.eth.max_priority_fee
    # except Exception:
    priority_fee = Web3.to_wei(2, "gwei")

    max_fee = int(base_fee * BASE_FEE_MULTIPLIER) + priority_fee

    tx = arb_exec.functions.multiCall(calls).build_transaction({
        "from":                 Web3.to_checksum_address(sender),
        "gas":                  int(gas_units * GAS_MULTIPLIER),
        "maxFeePerGas":         max_fee,
        "maxPriorityFeePerGas": priority_fee,
        "nonce":                w3.eth.get_transaction_count(
                                    Web3.to_checksum_address(sender), "pending"
                                ),
        "chainId":              w3.eth.chain_id,
        "value":                0,
    })

    # DSS-WO-ENG-015 R4 (batch parity): the batch path runs the SAME full
    # transaction policy as the single path — chain identity, configured
    # recipient, zero native value, gas/fee limits and monetary exposure.
    # Batch execution is not a weaker alternative.
    validate_transaction_policy(tx, chain_id=int(w3.eth.chain_id))
    return tx


# ====================== HELPER FUNCTION ======================
def encode_execute_call(arb_contract, arb_data: dict, force_balancer: bool, builder_tip, valid_until: int) -> bytes:
    """
    Encodes a single call to ArbExec.swap(...)
    """
    # ArbExec.swap(arb, lender, builderFeeBps, validUntilBlock)
    calldata = encode_call(
        arb_contract,
        "swap",
        [
            (
                arb_data["amountIn"],
                arb_data["minProfit"],
                arb_data["tokens"],
                arb_data["pools"],
                arb_data["fees"],
                arb_data["tokenIn"],
                arb_data["mode"]
            ),
            force_balancer,      # lender / force Balancer
            int(builder_tip),    # builderFeeBps
            valid_until
        ]
    )
    return calldata


# ====================== BUILD BATCH ======================
def build_batch_calls(func, arb_contract, opportunities: list) -> tuple:
    """
    opportunities = [
        {
            "amountIn": 1000000000000000000,
            "minProfit": 5000000000000000,
            "tokens": ["0xTokenA", "0xTokenB", "0xTokenA"],
            "pools": ["0xPool1", "0xPool2"],
            "fees": [3000, 3000],
            "tokenIn": "0xTokenA",
            "mode": 0
        },
        ...
    ]
    """
    calls = []
    total_gas_units = 0
    total_gas_usd = 0
    for opp in opportunities:
        arb_data, gas_units, gas_usd, builder_tip = func(opp, for_batch=True)
        if not arb_data:
            log.debug(f"Skipping batch call for opp with missing data: {opp} | will probably fail if executed")
            continue
        call_data = encode_execute_call(
            arb_contract,
            arb_data=arb_data,
            force_balancer=False,           # or False
            builder_tip=builder_tip,       # or 0
            # DSS-WO-ENG-018-R3 §R3-E: the batch item's validUntil is the
            # VALIDATED context's window (validation_block + 1 — the same
            # window the validator simulated), never a discovery-block
            # heuristic that could outlive the validation it relies on.
            # The executor's R3-E gate already refused items whose validated
            # context the head has moved past.
            valid_until=int(
                ((getattr(opp, "metadata", {}) or {}).get("validation_block")
                 if getattr(opp, "metadata", None) else None)
                or opp.block_number
            ) + 1,
        )
        calls.append(call_data)
        total_gas_units += gas_units
        total_gas_usd += gas_usd
    
    return calls, total_gas_units, total_gas_usd


def is_profitable_after_gas(
    profit_wei: int,
    token_in: str,
    gas_cost_usd: float,
    min_profit_usd: float = MIN_EXECUTION_PROFIT_USD,
) -> bool:
    """Return True if profit_wei exceeds gas cost + minimum threshold.

    DSS-WO-ENG-018 WS-D: this gate is now a thin wrapper over the ONE
    canonical net-profit calculation (``ExecutionEconomics``) instead of a
    second independent subtraction. Unsafe assumptions removed:
      * an unknown profit-token price is UNRESOLVED evidence — the gate
        fails closed (False) instead of silently pricing the token at the
        chain's native price (the old ``or NATIVE_PRICE_USD``);
      * unknown token decimals fail closed instead of assuming 18.

    Args:
        profit_wei:    Expected profit in token_in base units.
        token_in:      Token address for price lookup.
        gas_cost_usd:  Estimated gas cost in USD.
        min_profit_usd: Minimum net profit in USD required.
    """
    from tvl import token_decimals_or_none, token_price
    from optimizer.execution_economics import ExecutionEconomics
    try:
        decimals = token_decimals_or_none(token_in)
        price = token_price(token_in)
        if not decimals or decimals <= 0 or not price or price <= 0:
            log.debug(
                "Profit gate unresolved: token price/decimals unavailable "
                "for %s — fail closed (no native-price assumption)",
                token_in[:10],
            )
            return False
        # Convert the USD gas cost into the profit token's base units with
        # the SAME price evidence, then let ExecutionEconomics do the
        # canonical net arithmetic exactly once.
        gas_cost_token = int(round((gas_cost_usd / price) * (10 ** decimals)))
        economics = ExecutionEconomics(
            gross_profit_wei=max(0, int(profit_wei)),
            gas_cost_wei=max(0, gas_cost_token),
        )
        net_usd = (economics.deterministic_net_wei / (10 ** decimals)) * price
        if net_usd < min_profit_usd:
            log.debug(f"Profit gate: net=${net_usd:.4f} < min=${min_profit_usd:.2f}")
            return False
        return True
    except Exception as e:
        log.debug(f"Profit gate check failed: {e}")
        return False

def obfuscate_call_data(real_call_datas: list[bytes]) -> list[bytes]:
    """
    Mimics Solidity:
    bytes[] calldata obfuscated = new bytes[](5);
    for(uint i=0; i<5; i++) {
        obfuscated[i] = abi.encodePacked(
            bytes32(keccak256(abi.encode(block.timestamp, i))), 
            realCallData[i]
        );
    }
    """
    obfuscated = []
    
    for i, real_data in enumerate(real_call_datas):
        # 1. abi.encode(block.timestamp, i) → Solidity uint256 + uint256
        timestamp = int(time.time())  # Current timestamp (like block.timestamp)
        encoded_seed = encode(['uint256', 'uint256'], [timestamp, i])
        
        # 2. keccak256(encoded_seed) → 32 bytes
        junk_hash = keccak(encoded_seed)
        
        # 3. abi.encodePacked(bytes32, bytes) → junk_hash + real_data
        obfuscated_item = encode_packed(['bytes32', 'bytes'], [junk_hash, real_data])
        
        obfuscated.append(obfuscated_item)
    
    return obfuscated