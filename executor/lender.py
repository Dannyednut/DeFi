"""
executor/lender.py
==================
Lender selection for flash loan sourcing.

Priority order:
  1. Aave V3 flash loan   — zero fee on most chains, highest liquidity
  2. Balancer flash loan  — zero fee, good for tokens not on Aave
  3. Pool flash swap      — always available, 0.3% fee (mode 1)

Liquidity check: simplest accurate method is balanceOf(token) on the
lending pool contract. Aave holds the actual tokens in its pool contract.
Balancer holds tokens in the Vault.
"""
from __future__ import annotations

from dataclasses import dataclass

from web3 import Web3
from log import get_logger

log = get_logger("executor.lender")

# Balancer Vault addresses per chain
BALANCER_VAULTS: dict[int, str] = {
    1:         "0xBA12222222228d8Ba445958a75a0704d566BF2C8",  # Ethereum
    137:       "0xBA12222222228d8Ba445958a75a0704d566BF2C8",  # Polygon
    42161:     "0xBA12222222228d8Ba445958a75a0704d566BF2C8",  # Arbitrum
    8453:      "0xBA12222222228d8Ba445958a75a0704d566BF2C8",  # Base
    11155111:  "0xBA12222222228d8Ba445958a75a0704d566BF2C8",  # Sepolia
    # BSC, zkSync: Balancer not deployed
}

# Minimal ERC20 balanceOf ABI
_ERC20_BALANCE_ABI = [
    {
        "name": "balanceOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    }
]


@dataclass
class LenderChoice:
    force_balancer: bool
    mode: int           # 0 = external flash loan, 1 = pool flash swap
    lender_name: str    # for logging


def select_lender(
    w3: Web3,
    chain_id: int,
    token_in: str,
    amount_needed: int,
    for_mempool: bool = False
) -> LenderChoice:
    """
    Select the best available lender for the required flash loan amount.

    Args:
        w3:            Web3 instance.
        chain_id:      Current chain ID.
        token_in:      Token to borrow (checksummed).
        amount_needed: Amount required in token base units.
        aave_pool:     Aave V3 pool address from ChainConfig, or None.

    Returns:
        LenderChoice indicating which lender to use and the arb mode.
    """
    token_in = Web3.to_checksum_address(token_in)

    # ── 1. Balancer ───────────────────────────────────────────────────────────
    balancer_vault = BALANCER_VAULTS.get(chain_id)
    if balancer_vault and not for_mempool and not amount_needed == 0:
        try:
            available = _get_token_balance(w3, token_in, balancer_vault)
            if available >= amount_needed:
                log.debug(f"Lender: Balancer | available={available} needed={amount_needed}")
                return LenderChoice(
                    force_balancer=True,
                    mode=0,
                    lender_name="balancer",
                )
            else:
                log.debug(f"Balancer insufficient: available={available} needed={amount_needed}")
        except Exception as e:
            log.debug(f"Balancer liquidity check failed: {e}")

    # ── 2. Pool flash swap (mode 1) ───────────────────────────────────────────
    log.debug("Lender: pool flash swap (mode=1)")
    return LenderChoice(
        force_balancer=False,
        mode=1,
        lender_name="pool_flash_swap",
    )


def get_balancer_vault(chain_id: int) -> str | None:
    """Return Balancer Vault address for the given chain, or None."""
    return BALANCER_VAULTS.get(chain_id)


# Minimal ABIs for the flash-loan fee read (DSS-WO-ENG-018-R1 §R1-A).
# The fee percentage does NOT live on the Vault itself: the actual Balancer
# V2 interface exposes it through the ProtocolFeesCollector the Vault
# returns, because that collector is the contract which owns (and can
# change) the fee. Reading anything else would be evidence about the wrong
# contract.
_BALANCER_VAULT_FEE_ABI = [
    {
        "name": "getProtocolFeesCollector",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "address"}],
    }
]

_BALANCER_COLLECTOR_FEE_ABI = [
    {
        "name": "getFlashLoanFeePercentage",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    }
]

_ZERO_ADDRESS = "0x" + "00" * 20


def balancer_flash_loan_fee_wad(w3: Web3, chain_id: int) -> "int | None":
    """Current Balancer V2 flash-loan fee as an EXACT 18-decimal fixed-point
    integer (WAD), or ``None`` when it cannot be established.

    DSS-WO-ENG-018-R1 §R1-A: the lookup follows the actual Balancer V2
    interface — ``IVault.getProtocolFeesCollector()`` first, then
    ``IProtocolFeesCollector.getFlashLoanFeePercentage()`` on the returned
    collector. The value is a WAD fixed-point integer and is returned
    UNCONVERTED: consumers derive fee amounts only through exact integer
    arithmetic (:func:`balancer_flash_loan_fee_amount`) — never a float
    denominator, never a float-converted percentage.

    A failed Vault lookup, failed collector lookup or zero collector address
    leaves the fee UNRESOLVED (``None``) — economics fail closed on an
    unresolvable fee, never on an assumed zero.
    """
    vault = BALANCER_VAULTS.get(int(chain_id))
    if not vault:
        return None
    try:
        vault_contract = w3.eth.contract(
            address=Web3.to_checksum_address(vault),
            abi=_BALANCER_VAULT_FEE_ABI,
        )
        collector = str(vault_contract.functions.getProtocolFeesCollector().call())
        if not collector or collector.lower() == _ZERO_ADDRESS:
            log.debug("Balancer Vault returned no ProtocolFeesCollector — fee unresolved")
            return None
        collector_contract = w3.eth.contract(
            address=Web3.to_checksum_address(collector),
            abi=_BALANCER_COLLECTOR_FEE_ABI,
        )
        raw = int(collector_contract.functions.getFlashLoanFeePercentage().call())
        if raw < 0:
            return None
        return raw
    except Exception as e:
        log.debug(f"Balancer flash-loan fee lookup failed: {e}")
        return None


def balancer_flash_loan_fee_amount(amount_in: int, fee_wad: int) -> int:
    """The EXACT fee amount the Vault charges on a flash loan of ``amount_in``.

    Balancer V2's Vault computes the flash-loan fee with the FixedPoint
    library's ``mulUp`` — the product ``amount × feeWAD`` is divided by
    ``1e18`` and the result ROUNDS UP to the next whole unit whenever the
    division leaves a remainder. This helper reproduces that ceiling
    arithmetic bit-exactly (integer ceil division, no floats): the
    searcher's repayment cost is never understated. Rounding DOWN here
    would price the loan fee below what the contract actually repays.

    DSS-WO-ENG-018-R1 §R1-A + R2 §R2-A (mulUp correction).
    """
    if int(fee_wad) <= 0:
        return 0
    a = int(amount_in)
    w = int(fee_wad)
    # ceil(a × w / 1e18) — FixedPoint.mulUp semantics
    return -(-a * w // 10**18)


def balancer_flash_loan_fee(w3: Web3, chain_id: int) -> "Fraction | None":
    """Exact-rational view of the current Balancer flash-loan fee, or None
    when it cannot be established.

    Exact integer arithmetic: ``Fraction(wad, 10**18)`` with integer
    numerator and denominator — a float denominator would make the
    percentage itself inexact. Consumers that need a fee AMOUNT must use
    :func:`balancer_flash_loan_fee_amount` (the Vault-exact floor), not
    float multiplication.

    Resolves via the ProtocolFeesCollector — see
    :func:`balancer_flash_loan_fee_wad` (DSS-WO-ENG-018-R1 §R1-A).
    """
    from fractions import Fraction
    wad = balancer_flash_loan_fee_wad(w3, chain_id)
    if wad is None:
        return None
    return Fraction(int(wad), 10**18)


def verify_lender_mode(
    w3: Web3,
    chain_id: int,
    token_in: str,
    amount_needed: int,
    mode: int,
) -> bool:
    """Verify the VALIDATED lender mode is still executable for this amount.

    DSS-WO-ENG-018 WS-B: the mode used for validation is the mode used for
    economics, adversarial simulation and construction. If execution-relevant
    state changed (mode 0: the Balancer Vault no longer holds enough of the
    borrow token), this returns False and the executor must FAIL CLOSED —
    never silently substitute the other, unvalidated mode.
    """
    token_in = Web3.to_checksum_address(token_in)
    if int(mode) == 1:
        # Pool flash swap: no external liquidity precondition — the first
        # route pool lends from its own reserves.
        return True
    if int(mode) != 0:
        return False
    balancer_vault = BALANCER_VAULTS.get(int(chain_id))
    if not balancer_vault:
        return False
    try:
        available = _get_token_balance(w3, token_in, balancer_vault)
        return available >= max(0, int(amount_needed))
    except Exception as e:
        log.debug(f"Lender-mode feasibility check failed: {e}")
        return False


def _get_token_balance(w3: Web3, token: str, holder: str) -> int:
    """Return ERC20 balance of `holder` for `token`."""
    contract = w3.eth.contract(
        address=Web3.to_checksum_address(token),
        abi=_ERC20_BALANCE_ABI,
    )
    return contract.functions.balanceOf(
        Web3.to_checksum_address(holder)
    ).call()
