"""
Enhanced Base Detector
==================
Base class for all opportunity detectors with shared utilities.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from web3 import Web3
    from graph import TokenGraph, ArbitrageCycle
    from logger import OppLogger, Opportunity
    from cache import PoolCache

from config import (
    get_chain, ARB_EXEC_ABI,
    NATIVE_PRICE_USD, MIN_PROFIT_USD,
    DEFAULT_GAS_UNITS, GAS_MULTIPLIER,
)
from tvl import token_price as _oracle_price
from optimizer.quoter import quote_exact_input
from log import get_logger
log = get_logger("base")

ARB_EXEC_ADDRESS = get_chain().arb_exec_address


# ══════════════════════════════════════════════════════════════════════════════
# DSS-WO-ENG-019 §C — definitive `no arb` contract revert
# ══════════════════════════════════════════════════════════════════════════════

# Solidity's Error(string) selector — the canonical revert-reason encoding.
_ERROR_STRING_SELECTOR = "0x08c379a0"
# The exact revert reason the ArbExec contract emits when a cycle yields
# nothing. Only THIS exact reason (or its Error(string) encoding) is
# recognized — never a substring, never any other revert.
NO_ARB_REVERT_REASON = "no arb"


class NoArbRevert(Exception):
    """The contract simulation definitively reverted with `no arb`.

    Not a generic contract/RPC failure: the contract itself determined the
    cycle yields nothing, so the caller returns the no-profit result WITHOUT
    falling back to Python simulation (DSS-WO-ENG-019 §C). Every other
    revert reason keeps the existing fallback behavior."""


def _message_reason(text: str) -> str | None:
    """The revert reason carried by a Web3/RPC exception message, with the
    standard revert prefixes stripped — or None when nothing remains."""
    t = text.strip().lower()
    for prefix in (
        "execution reverted:",
        "vm exception while processing transaction: revert",
        "vm exception while processing transaction: reverted",
        "revert:",
        "reverted:",
        "revert",
    ):
        if t.startswith(prefix):
            t = t[len(prefix):].strip()
            break
    return t or None


def _decode_error_string_payload(text: str) -> str | None:
    """Decode the ABI-encoded string inside an ``Error(string)`` revert-data
    payload (selector 0x08c379a0 + offset word + length word + data word(s)).
    ``text`` must start at the selector; any non-hex suffix terminates the
    payload. Returns None when the payload is not a decodable Error(string)."""
    try:
        low = text.strip().lower()
        if not low.startswith(_ERROR_STRING_SELECTOR):
            return None
        hex_chars = []
        for ch in low[len(_ERROR_STRING_SELECTOR):]:
            if ch in "0123456789abcdef":
                hex_chars.append(ch)
            else:
                break
        body = bytes.fromhex("".join(hex_chars)) if hex_chars else b""
        if len(body) < 64:
            return None
        offset = int.from_bytes(body[:32], "big")
        if offset + 32 > len(body):
            return None
        length = int.from_bytes(body[offset:offset + 32], "big")
        if length <= 0 or offset + 32 + length > len(body):
            return None
        return body[offset + 32:offset + 32 + length].decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def _is_no_arb_revert(exc: BaseException) -> bool:
    """Recognize the definitive `no arb` revert (DSS-WO-ENG-019 §C).

    Matches, on the EXACT reason only (case-insensitive):
    * the observed Web3/RPC exception message form, e.g.
      ``execution reverted: no arb`` (prefixes stripped, exact equality —
      ``no arbitrary …`` or any other reason is NOT classified as no arb);
    * the encoded ``Error(string)`` revert data (selector ``0x08c379a0`` with
      the ABI-encoded string ``no arb``), whether carried on the exception's
      ``data`` attribute (web3 ``ContractLogicError``) or embedded in the
      message text by the RPC.

    Any other revert reason or RPC error returns False and keeps the existing
    fallback behavior."""
    candidates = [str(exc)]
    data = getattr(exc, "data", None)
    if isinstance(data, str):
        candidates.append(data)
    elif isinstance(data, dict):
        candidates.extend(str(v) for v in data.values() if isinstance(v, str))
    for t in candidates:
        if not t:
            continue
        low = t.lower()
        sel = low.find(_ERROR_STRING_SELECTOR)
        if sel != -1 and _decode_error_string_payload(low[sel:]) == NO_ARB_REVERT_REASON:
            return True
        reason = _message_reason(low)
        if reason == NO_ARB_REVERT_REASON:
            return True
    return False

class BaseDetector(ABC):
    """Base class for all opportunity detectors."""
    
    name: str = "base"
    
    def __init__(self, w3: "Web3", graph: "TokenGraph", logger: "OppLogger", cache: "PoolCache", chain_id: int):
        self.w3 = w3
        self.graph = graph
        self.logger = logger
        self.cache = cache
        self.chain_id = chain_id
        self._arb_exec = None
        
        if ARB_EXEC_ADDRESS:
            try:
                self._arb_exec = w3.eth.contract(
                    address=w3.to_checksum_address(ARB_EXEC_ADDRESS),
                    abi=ARB_EXEC_ABI,
                )
            except Exception as e:
                log.warning(f"Could not load ArbExec contract: {e}")
    
    arb_kind = None
    # Scheduling policy for the canonical OpportunityEngine. Expensive detectors
    # should normally run only when relevant state changed; independent detectors
    # may opt into a periodic cadence.
    requires_touched_pools: bool = False
    block_interval: int = 1

    def _opportunity(self, *, opp_type, block_number: int, tokens=None, pools=None,
                     fees=None, dexes=None, estimated_profit_usd: float = 0.0,
                     estimated_profit_ratio: float = 0.0, amount_in_usd: float = 0.0,
                     confidence: float = 0.5, metadata: dict | None = None):
        """Build the canonical Opportunity schema for every detector."""
        from logger import Opportunity
        meta = dict(metadata or {})
        meta.setdefault("detector", self.name)
        if self.arb_kind is not None:
            meta.setdefault("arb_kind", self.arb_kind.value)
        meta.setdefault("validation_status", "discovered")
        meta.setdefault("execution_simulated", False)
        meta.setdefault("execution_ready", False)
        return Opportunity(
            opp_type=opp_type, chain_id=self.chain_id, block_number=block_number,
            timestamp=__import__("time").time(), tokens=list(tokens or []),
            pools=list(pools or []), fees=list(fees or []), dexes=list(dexes or []),
            estimated_profit_usd=float(estimated_profit_usd),
            estimated_profit_ratio=float(estimated_profit_ratio),
            amount_in_usd=float(amount_in_usd), confidence=float(confidence), metadata=meta,
        )

    @abstractmethod
    def on_block(self, block_number: int) -> list["Opportunity"]:
        """Called on every new block."""
        ...
    
    def on_new_pool(self, pool_address: str, dex_name: str) -> None:
        """Called when a new pool is detected."""
        pass
    
    # ══════════════════════════════════════════════════════════════════════════════
    # SIMULATION UTILITIES
    # ══════════════════════════════════════════════════════════════════════════════
    
    def simulate_cycle(
        self,
        cycle: "ArbitrageCycle",
        amount_in_wei: int,
    ) -> tuple[tuple | None, int, bool]:
        """
        Simulate arbitrage cycle.
        Returns (ad_tuple, profit_raw, via_contract).
        ad_tuple: sorted ArbData from yieldOut() — None for 3+ pools or fallback
        profit_raw: profit in token base units
        via_contract: True if contract simulation was used

        DSS-WO-ENG-019 §C: a definitive `no arb` contract revert is the
        contract's own negative simulation answer — it returns the existing
        no-profit result ``(None, 0, True)`` WITHOUT invoking the Python
        fallback simulation (``via_contract`` stays True because the
        contract, not the fallback, produced the answer).
        """
        # The current ArbExec contract supports its V2/V3 route encoding.
        # Non-Uniswap curves (Curve, SyncSwap, etc.) are quote-supported but are
        # intentionally kept out of the executor until their route ABI is wired.
        from routing import execution_capability
        protocols = [
            getattr(self.graph.get_edge_by_pool_and_tokens(cycle.pools[i], cycle.tokens[i], cycle.tokens[i + 1]), "protocol", "")
            for i in range(len(cycle.pools))
        ]
        execution_supported = execution_capability(protocols)[0]
        # 2-pool: use yieldOut(amountIn=0) — auto-calculates optimal on-chain
        if self._arb_exec and execution_supported:
            try:
                ad, profit = self._simulate_via_contract(cycle, 0)
            except NoArbRevert:
                # definitive negative simulation result from the contract —
                # no fallback simulation, no catch-up slippage math
                return None, 0, True
            if ad is not None and profit > 0:
                return ad, profit, True
    
        # contract unavailable: slippage math with probe amount
        # multicall3_bulk_refresh(self.w3, self.graph, self.cache, cycle.pools)
        profit_raw = self._simulate_slippage_profit(cycle, amount_in_wei)
        if profit_raw and profit_raw > 0:
            return None, profit_raw, False
        return None, 0, False
    
    def _simulate_via_contract(
        self,
        cycle: "ArbitrageCycle",
        amount_in_wei: int,
    ) -> tuple[tuple | None, int]:
        """
        Call ArbExec.yieldOut() via eth_call.
        Returns (ad_tuple, profit_wei) where ad_tuple is the full sorted ArbData.
        Returns (None, 0) on failure — EXCEPT a definitive `no arb` revert
        (DSS-WO-ENG-019 §C), which raises ``NoArbRevert`` so simulate_cycle()
        can return the no-profit result without Python fallback; any other
        revert reason or RPC error keeps the (None, 0) fallback behavior.
        """
        try:
            arb_data = (
                int(amount_in_wei),
                0,
                [self.w3.to_checksum_address(t) for t in cycle.tokens],
                [self.w3.to_checksum_address(p) for p in cycle.pools],
                [int(f * 100) for f in cycle.fees],
                self.w3.to_checksum_address(cycle.tokens[0]),
                0,
            )
            ad, profit = self._arb_exec.functions.yieldOut(arb_data).call()
            return ad, profit
        except Exception as e:
            # DSS-WO-ENG-019 §C: propagate ONLY the exact `no arb` revert —
            # never classify other reverts or RPC errors as no arb.
            if _is_no_arb_revert(e):
                log.debug(f"Contract simulation definitive no-arb revert: {e}")
                raise NoArbRevert(str(e)) from e
            log.debug(f"Contract simulation error: {e}")
            return None, 0
    
    def _wei_to_usd(self, wei: int, token_address: str) -> float:
        """Convert wei to USD."""
        price = _oracle_price(token_address) or NATIVE_PRICE_USD
        return (wei / 1e18) * price
    
    def _estimate_gas_usd(self, gas_units: int = DEFAULT_GAS_UNITS) -> tuple[float | None, int | None]:
        """Estimate gas cost. Returns ``(gas_cost_usd, gas_cost_wei)``.

        The declared ``float`` return type previously contradicted the
        tuple actually returned on success (and ``0.0`` on failure), which
        broke scalar consumers such as LiquidationScanner.on_block.

        DSS-WO-ENG-018 WS-A/WS-D: a failure (gas-price RPC error, missing
        native price) now returns ``(None, None)`` instead of a zero-cost
        estimate — a gas-price lookup failure must NEVER become zero gas,
        and the tuple shape is preserved for every caller. A ``None`` gas
        estimate means "gas economics unresolved": detectors keep their
        gross/viability screening but must not net a gas cost they do not
        have, and downstream economics fail closed rather than assume
        free execution.
        """
        try:
            from config import get_chain
            native_addr = get_chain().wrapped_native
            native_price = _oracle_price(native_addr) or NATIVE_PRICE_USD
            gas_price_wei = self.w3.eth.gas_price
            if not gas_price_wei or gas_price_wei <= 0:
                raise ValueError("gas-price lookup returned no positive price")
            gas_cost_wei = gas_price_wei * gas_units * GAS_MULTIPLIER
            gas_cost_eth = gas_cost_wei / 1e18
            return gas_cost_eth * native_price, gas_cost_wei
        except Exception as e:
            log.debug(f"Gas cost estimate failed: {e}")
            return None, None
    
    def _reserve_math_out(
        self,
        amount_in: int,
        reserve_in: int,
        reserve_out: int,
        fee_bps: int = 30,
    ) -> int:
        """Standard x*y=k output with fee."""
        if reserve_in == 0 or reserve_out == 0:
            return 0
        fee_num = 10_000 - fee_bps
        num = amount_in * fee_num * reserve_out
        den = reserve_in * 10_000 + amount_in * fee_num
        return num // den if den > 0 else 0
    
    def _is_above_min_profit(self, net_profit_usd: float) -> bool:
        return net_profit_usd >= MIN_PROFIT_USD

    def _simulate_slippage_profit(self, cycle: "ArbitrageCycle", amount_in: int) -> Optional[int]:
        """
        Walks the cycle path and computes real output using AMM reserves (simulates slippage).
        Returns net profit in raw token units.
        """
        try:
            if all("V3" in x for x in cycle.dexes):
                current_amount = quote_exact_input(
                    self.w3,
                    cycle.tokens,
                    [int(cycle.fees[i] * 100) for i in range(len(cycle.fees))],
                    int(amount_in)
                )
                if current_amount:
                    # log.info(f"Final amount: {current_amount}, amount_in: {amount_in}, profit: {current_amount - amount_in}")
                    return current_amount - amount_in
                return None

            current_amount = amount_in
            for i, pool_addr in enumerate(cycle.pools):
                t_in = cycle.tokens[i]
                t_out = cycle.tokens[i + 1]
                edge = self.graph.get_edge_by_pool_and_tokens(pool_addr, t_in, t_out)
                
                if not edge:
                    return None
                    
                if edge.protocol in {"curve", "syncswap"}:
                    from config import get_chain
                    from protocols import CurveAdapter, SyncSwapAdapter, PoolRef
                    dex_cfg = next((d for d in get_chain().dexes if d.name == edge.dex_name), None)
                    if dex_cfg is None:
                        return None
                    adapter = CurveAdapter(self.w3, dex_cfg) if edge.protocol == "curve" else SyncSwapAdapter(self.w3, dex_cfg)
                    ref = PoolRef(edge.pool_address, edge.protocol, edge.dex_name, edge.token_in, edge.token_out, edge.fee_bps, edge.metadata)
                    quote = adapter.quote_exact_in(ref, t_in, int(current_amount))
                    if quote is None:
                        return None
                    current_amount = quote.amount_out
                elif edge.version == 2:
                    if edge.reserve_in <= 0 or edge.reserve_out <= 0:
                        return None
                    current_amount = self._reserve_math_out(
                        current_amount, edge.reserve_in, edge.reserve_out, edge.fee_bps
                    )
                elif edge.version == 3:
                    # Production Spec 4.2 — exact V3 quoting through the
                    # Quoter adapter (quote_exact_input), which replaces the
                    # retired hand-rolled tick-math helper (removed by
                    # DSS-WO-ENG-017 §4A — its only call site had been
                    # commented out).
                    current_amount = quote_exact_input(
                        self.w3,
                        [t_in, t_out],
                        [int(cycle.fees[i] * 100)],
                        int(current_amount)
                    )
                else:
                    return None
                    
                if current_amount is None or current_amount <= 0:
                    return None
            log.info(f"Final amount: {current_amount}, amount_in: {amount_in}, profit: {current_amount - amount_in}")
            return current_amount - amount_in
        except Exception as e:
            log.error(f"Error simulating slippage profit: {e}")
            return None

    
    # ══════════════════════════════════════════════════════════════════════════════
    # COMPETITION ANALYSIS
    # ══════════════════════════════════════════════════════════════════════════════
    
    def _estimate_competition(
        self,
        pools: list[str],
        dexes: list[str],
    ) -> str:
        """
        Estimate competition level for an opportunity.
        Returns: "low", "medium", or "high"
        """
        # Known high-competition pools
        HIGH_COMPETITION_POOLS = {
            "0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640",  # USDC/ETH UniV3 5bp
            "0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8",  # USDC/ETH UniV3 30bp
        }
        
        high_comp_count = sum(1 for p in pools if p.lower() in HIGH_COMPETITION_POOLS)
        
        if high_comp_count > 0 or len(pools) == 2:
            return "high"
        
        # Check for common DEX patterns
        unique_dexes = set(dexes)
        if len(unique_dexes) > 1 or len(pools) == 3:
            return "medium"  # Cross-DEX is more competitive
        
        return "low"
