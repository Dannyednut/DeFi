"""

Enhanced Cycle Detector

==================

Detects DEX-DEX, Triangular, and Multi-hop arbitrage opportunities.

"""

from __future__ import annotations

import time

from detectors.base import BaseDetector
from logger import Opportunity, OppType
from routing import ArbKind
from graph import ArbitrageCycle
from config import get_chain, NATIVE_PRICE_USD, DEFAULT_GAS_UNITS
from tvl import token_price, profit_in_best_unit, token_decimals
from log import get_logger
from utils.multicall3 import multicall3_batch_yieldOut, multicall3_batch_quote_v3
log = get_logger("cycles")



# Amount to simulate with — 1 ETH equivalent in wei (18 decimals)

# For stablecoin-rooted cycles we rebase to 1000 USD worth later.

SIMULATION_AMOUNT_WEI = 10 ** 18


ARB_EXEC_ADDRESS = get_chain().arb_exec_address


def _filter_pool_conflicts(cycles: list) -> list:

    """

    Filter cycles to ensure no two selected cycles share any pool.

    Uses greedy selection based on log_weight_sum (lower is better).

    

    Algorithm:

    1. Sort cycles by log_weight_sum ascending (lower = better arbitrage)

    2. Greedy selection: pick best cycle, exclude all cycles sharing any of its pools

    3. Continue until no cycles remain

    """

    if not cycles:
        return []

    # Sort by log_weight_sum ascending - best (lowest) weight gets priority
    sorted_cycles = sorted(cycles, key=lambda c: c.log_weight_sum)

    selected = []
    used_pools: set[str] = set()
    unique_cycles = {}

    for cycle in sorted_cycles:
        c_key = tuple(sorted(cycle.pools))
        cycle_pools = set(cycle.pools)

        if c_key in unique_cycles:
            continue

        # Check if any pool in this cycle is already used
        if cycle_pools & used_pools:
            continue  # Conflict exists - skip this cycle

        # No conflict - select this cycle
        selected.append(cycle)
        used_pools.update(cycle_pools)
        unique_cycles[c_key] = cycle

    return selected    


class CycleDetector(BaseDetector):
    arb_kind = ArbKind.CYCLE

    """

    Detects arbitrage opportunities via graph cycle detection.

    Covers DEX-DEX, Triangular, and Multi-hop strategies.

    """

    name = "cycles"
    requires_touched_pools = True

    def __init__(self, w3, graph, logger, cache, chain_id):
        super().__init__(w3, graph, logger, cache, chain_id)
        chain = get_chain()
        
        # Use wrapped native + stablecoins as cycle sources
        self._source_tokens = [chain.wrapped_native] + chain.stablecoins
        
        # Cached gas cost per block — fetched once, reused for all cycles in that block
        self._cached_gas_usd: float = 0.0
        self._cache_gas_wei: int = 0
        self._cached_gas_block: int = -1
        
        # PERFORMANCE: Simple cycle cache to avoid recomputation
        # Key: pool_address, Value: (timestamp, cycles) - TTL 30 seconds
        self._cycle_cache: dict[str, tuple[float, list]] = {}
        self._cache_ttl = 30.0  # seconds

    

    def on_block(self, block_number: int, touched_pools: set[str] = None,
                 scheduled_seeds: set[str] = None) -> list[Opportunity]:
        """Reactive event-gated scan, plus the MI-102B scheduled mode.

        ``touched_pools`` (reactive): pools whose state actually changed in
        this block -- the Spec 3.3 smart targeted scan below.

        ``scheduled_seeds`` (MI-102B): bounded search origins supplied by the
        OpportunityEngine's periodic event-independent pass (anchor +
        TVL-ranked universe venues, plus newly registered pools). These are
        NOT synthetic events: no pool state is fabricated and nothing is
        pretended to have emitted an event -- the identical
        ``find_cycles(must_include_pool=...)`` search simply runs from the
        given origins against whatever state the graph currently holds.

        ``touched_pools`` always takes precedence when non-empty.
        """
        if self.graph.pool_count < 2:
            return []

        # Cache gas price once per block — avoid 1 RPC call per cycle
        # DSS-WO-ENG-018 WS-A/WS-D: on a gas-price lookup failure the cache
        # holds (None, None) — gas economics are UNRESOLVED, never zero-cost.
        if self._cached_gas_block != block_number:
            self._cached_gas_usd, self._cache_gas_wei = self._estimate_gas_usd()
            self._cached_gas_block = block_number
        gas_usd = self._cached_gas_usd
        gas_wei = self._cache_gas_wei

        

        # SMART TARGETED SCAN (Spec 3.3):

        # Instead of a cold DFS from arbitrary source tokens, we strictly execute 

        # the pathfinder originating FROM the pools that were actually touched (reserve-updated).

        # We use must_include_pool to guarantee the cycle incorporates the volatile edge,

        # completely eliminating redundant scans over static parts of the multigraph.

        # cycles = []

        scan_pools = touched_pools if touched_pools else scheduled_seeds
        if scan_pools: # Reactive: actual volatility. Scheduled: bounded universe seeds.
            seen_cycles = set()
            all_cycles = []
            for pool_addr in scan_pools:
                pool_cycles = self.graph.find_cycles(must_include_pool=pool_addr, min_profit_ratio=0.0005,)

                # cycles.extend(pool_cycles)

                if pool_cycles:
                    # Filter already-seen cycles
                    new_cycles = [c for c in pool_cycles if tuple(sorted(c.pools)) not in seen_cycles]
                    all_cycles.extend(new_cycles)
                    seen_cycles.update(tuple(sorted(c.pools)) for c in new_cycles)

            # Cleanup old cache entries (simple expiration)
            expired = [k for k, v in self._cycle_cache.items() if time.time() - v[0] > self._cache_ttl * 2]
            for k in expired:
                del self._cycle_cache[k]

            if not all_cycles:
                return []

            log.debug(f"Block {block_number}: {len(all_cycles)} unique cycles from {len(scan_pools)} pools")

            # for c in all_cycles:
            #     log.debug(f"Cycle: pools={c.pools}, dexes={c.dexes}, tokens={c.tokens}, fees={c.fees}, log_weight={c.log_weight_sum}")

            return self.simulate_and_build(all_cycles, block_number, gas_usd, gas_wei)

        return []

    def simulate_and_build(self, cycles: list[ArbitrageCycle], block_number, gas_usd, gas_wei=0, name='Cycle') -> list[Opportunity]:

        # CycleDetector owns genuine graph cycles only. Direct two-pool
        # fragmentation is exclusively CrossProtocolDetector's thesis.
        # cycles = [c for c in cycles if len(getattr(c, "pools", [])) >= 3]
        # Filter pool conflicts BEFORE simulation to avoid wasting resources
        cycles = _filter_pool_conflicts(cycles)
        if name == 'SharpeCycle':
            log.debug(f"[Sharpe] Block {block_number}: {len(cycles)} cycles after pool conflict filtering")
        # Rotate FIRST, then size the nominal probe on the actual (post-rotation)
        # starting token. Sizing before rotation left the integer denominated in
        # the previous start token (e.g. a $10 USDC probe misread as WETH-wei),
        # which starved or zeroed the fallback simulator (R1, DSS-WO-MI-102A).
        cycles = [c.rotate_to_best_start(self.graph) for c in cycles]
        for c in cycles:
            c.set_amount_in_wei()
        
        # Batch yieldOut via Multicall3
        results = {}
        if ARB_EXEC_ADDRESS:
            results = multicall3_batch_yieldOut(self.w3, ARB_EXEC_ADDRESS, cycles, chunk_size=3)
        else:
            pure_v3_cycles = [c for c in cycles if all("V3" in x for x in c.dexes)]
            results = multicall3_batch_quote_v3(self.w3, pure_v3_cycles)
            

        opportunities = []

        for idx, raw_cycle in enumerate(cycles):

            # 1. Rotate to best starting token (WETH > Stables > Top TVL)

            # cycle = raw_cycle.rotate_to_best_start(self.graph)

            

            # 2. FIRST LAYER VALIDATION (PRODUCTION SPEC 4.2.1)

            # Test a minimal nominal amount (e.g., $10 equivalent) strictly off-chain in Python.

            # If a $10 input yields a > $10 output, it perfectly proves the path is mathematically viable.

            # We defer the heavy calculus (finding the peak TVL utilization) to the Optimality Solver plugin.

            root_token = raw_cycle.tokens[0]
            root_dec = token_decimals(root_token)

            # price = token_price(root_token) or NATIVE_PRICE_USD
            # target_usd = 10.0  # Nominal probe amount
            # sim_amount = int((target_usd / price) * (10 ** root_dec))

            # 3. Off-Chain Python Execution (Zero API Rate Limits)

            # The First Layer Validation relies on onchain simulation, fallback to python mathematical engine.
            if idx in results:
                ad_tuple, token_profit_raw = results[idx]
                via_contract = bool(ad_tuple)
            else:
                log.debug(f"Simulating cycle {raw_cycle.pools[0][:10]}")
                ad_tuple, token_profit_raw, via_contract = self.simulate_cycle(raw_cycle, raw_cycle.amount_in_wei)
                # DSS-WO-ENG-019 §C: via_contract=True with a None ad_tuple is
                # the definitive contract `no arb` answer — the Python fallback
                # did NOT run, and the debug log must not claim it did.
                if via_contract and ad_tuple is None:
                    log.debug(f"Cycle {raw_cycle.pools[0][:10]}...: contract simulation definitive no-arb (no Python fallback)")
                else:
                    log.debug(f"Cycle {raw_cycle.pools[0][:10]}...: simulation fallback with profit {token_profit_raw}")

            if token_profit_raw is None or token_profit_raw <= 0:
                continue

            # Detector stage is quote/discovery only. Exact execution validation
            # is centralized in OpportunityEngine so every detector gets the
            # identical validation contract and no detector can bypass it.
            sim_amount = int(ad_tuple[0]) if ad_tuple else raw_cycle.amount_in_wei
            
            # Guard against zero simulation amount
            if sim_amount <= 0:
                log.debug(f"Skipping cycle {raw_cycle.pools[0][:10]}...: zero sim_amount (ad_tuple={ad_tuple})")
                continue

            # Path passed First Layer Validation!

            # Update contexts formatting for the Broadcaster using the Nominal numbers!
            token_profit_human = token_profit_raw / (10 ** root_dec)
            profit_value, profit_unit = profit_in_best_unit(root_token, token_profit_human)

            # For the USD filter, we map the nominal $10 profit to USD.
            profit_usd = profit_value if profit_unit == "USD" else 0
            gas_multiplier = 0.5 * len(raw_cycle.pools)
            # DSS-WO-ENG-018 WS-A: gas economics may be UNRESOLVED (a
            # gas-price lookup failure returns None, never zero). A None
            # estimate must not crash the multiplier math below and must
            # never be treated as a free execution.
            gas_usd = gas_usd * gas_multiplier if gas_usd is not None else None
            gas_wei = int(gas_wei * gas_multiplier) if (gas_wei and root_token == get_chain().wrapped_native) else 0
            # Informational detector-stage net figure: a NOMINAL probe's
            # profit minus a FULL-TRADE gas approximation. DSS-WO-ENG-018
            # WS-A: this heuristic must not act as a final
            # execution-profitability gate — a $10 probe charged the final
            # trade's gas used to discard genuinely profitable larger
            # trades. The gross/viability screens below (positive contract
            # quote, % return constraint) stay; the authoritative
            # minimum-net-profit decision is the canonical economics
            # enrichment (optimizer.opportunity_economics.enrich) made on
            # execution-grade evidence.
            net_profit_usd=(profit_usd - gas_usd) if (profit_usd and gas_usd is not None and via_contract) else profit_usd

            # Since the First Layer is just proving viability, we evaluate the % return
            # A $1 profit on a $10 input tells us the path has exactly a 10% return constraint.
            # We ignore fixed gas costs here because a $10 probe wouldn't cover $2 gas.

            profit_pct = (token_profit_raw / sim_amount) * 100
            if profit_pct < 0.005 and via_contract:
                continue

            # ── 6-tier classification using BOTH hop count AND cross-DEX flag ──
            #
            #  hops │  same-DEX          │  cross-DEX
            # ──────┼────────────────────┼─────────────────
            #   2   │  SAME_DEX_CYCLE    │  DEX_SPREAD      ← main arb signal
            #   3   │  TRIANGULAR        │  CROSS_DEX_TRI   ← strong signal
            #  4-5  │  MULTI_HOP         │  CROSS_DEX_MULTI  ← complex arb
            #

            is_cross = raw_cycle.is_cross_dex
            hops     = raw_cycle.hop_count

            if hops == 2:
                opp_type   = OppType.DEX_SPREAD if is_cross else OppType.SAME_DEX_CYCLE
                confidence = 0.9 if is_cross else 0.2
            elif hops == 3:
                opp_type   = OppType.CROSS_DEX_TRI if is_cross else OppType.TRIANGULAR
                confidence = 0.85 if is_cross else 0.7
            else:
                opp_type   = OppType.CROSS_DEX_MULTI if is_cross else OppType.MULTI_HOP
                confidence = 0.75 if is_cross else 0.55

            # Skip same-DEX 2-hop noise unless profit is extraordinary
            if opp_type == OppType.SAME_DEX_CYCLE and profit_pct < 0.1:
                continue

            competition = self._estimate_competition(raw_cycle.pools, raw_cycle.dexes)

            # Amount in USD based on the pure nominal input size
            root_price = token_price(root_token)
            amount_in_usd = (sim_amount / (10 ** root_dec)) * (root_price or NATIVE_PRICE_USD) if via_contract else 10
            fees_pip = [int(f * 100) for f in raw_cycle.fees]


            opp = Opportunity(
                opp_type=opp_type,
                chain_id=self.chain_id,
                block_number=block_number,
                timestamp=time.time(),
                tokens=raw_cycle.tokens,
                pools=raw_cycle.pools,
                dexes=raw_cycle.dexes,
                estimated_profit_ratio=raw_cycle.estimated_profit_ratio,
                estimated_profit_usd=profit_usd,
                amount_in_usd=amount_in_usd,
                gas_cost_usd=gas_usd,
                net_profit_usd=net_profit_usd,
                simulated_via_contract=False,
                simulation_profit_wei=0,
                competition_level=competition,
                confidence=confidence,
                metadata={
                    "hop_count":          raw_cycle.hop_count,
                    "is_cross_dex":       raw_cycle.is_cross_dex,
                    "dex_count":          len(set(raw_cycle.dexes)),
                    "fees_bps":           raw_cycle.fees,
                    "fees_pip":           fees_pip,            # ← NEW: pip format for executor
                    "versions":           raw_cycle.versions,
                    "cycle_type":         raw_cycle.cycle_type,
                    "log_weight":         raw_cycle.log_weight_sum,
                    "profit_pct":         profit_pct,
                    "profit_native":      round(token_profit_human, 8) if token_profit_raw > 0 else 0,
                    "profit_wei":         token_profit_raw,
                    "profit_unit":        profit_unit,
                    "gas_units":          DEFAULT_GAS_UNITS * gas_multiplier,
                    # DSS-WO-ENG-018 WS-A: detector gas evidence availability.
                    # False = the gas-price lookup failed this block; the
                    # detector kept gross/viability screening only and the
                    # canonical economics must treat gas as UNRESOLVED
                    # (fail closed), never as free execution.
                    "detector_gas_estimated": gas_usd is not None,
                    # ESTIMATED GAS COST, denominated in tokenIn base units
                    # ONLY because it is forced to 0 unless the root (borrowed)
                    # token IS the chain's wrapped native — native wei and
                    # tokenIn wei are then the same unit. For any other root
                    # token this stays 0: a native-currency gas figure must
                    # never be assigned to a token-denominated
                    # ArbData.minProfit (DSS-WO-ENG-017 §2). Gas economics
                    # otherwise live off-chain (is_profitable_after_gas /
                    # execution_economics).
                    "min_profit":         gas_wei,
                    "root_token":         root_token,
                    "arb_data":           ad_tuple,            # ← NEW: sorted ArbData for executor
                    "optimal_amount_in":  int(ad_tuple[0]) if ad_tuple else None,  # ← NEW
                    "is_mempool":         False,               # ← set True by mempool pipeline
                    "detector": self.name,
                    "arb_kind": self.arb_kind.value,
                    "validation_status": "quote_validated",
                    "execution_simulated": False,
                    "execution_ready": False,
                    "requires_exact_validation": True,
                    "quote_profit_wei": token_profit_raw,
                    "execution_supported": __import__("routing").execution_capability([
                        getattr(self.graph.get_edge_by_pool_and_tokens(raw_cycle.pools[i], raw_cycle.tokens[i], raw_cycle.tokens[i + 1]), "protocol", "")
                        for i in range(len(raw_cycle.pools))
                    ])[0],
                },

            )

            opportunities.append(opp)

        

        log.info(f"Block {block_number}: {len(opportunities)} opportunities built from {len(cycles)} cycles")
        return sorted(opportunities, key=lambda x: (x.net_profit_usd, x.metadata.get("hop_count", 0)))

# The unregistered CycleDetector subclass that sourced two-pool candidates
# from the external sharpe.ai API via GeckoTerminal related-pool lookups was
# retired by DSS-WO-ENG-017 §3F: it was never registered in main.py, had no
# test and no documentation, collided with its parent's detector name
# ('cycles' — which would have corrupted detector provenance in the
# canonical engine), was network-bound at detection time, and produced the
# same executable two-pool cross-DEX routes CycleDetector already discovers
# from local graph state. An external-API signal source is a future
# strategy-research option, not an active detector.
