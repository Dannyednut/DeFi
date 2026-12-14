"""Protocol-specific opportunity detectors.

Each detector owns exactly one arbitrage thesis.  Shared opportunity shaping,
validation, economics and ranking live outside the detectors.
"""
from __future__ import annotations

from detectors.base import BaseDetector
from bounded_discovery import BoundedDiscoveryConfig, normalize_pair
from logger import Opportunity, OppType
from config import get_chain, MIN_LIQUIDITY_USD
from routing import ArbKind, execution_capability
from log import get_logger

log = get_logger("protocol_opportunities")


def _is_stable(addr: str) -> bool:
    """True if `addr` is a genuine stablecoin on the active chain.

    NOTE: this intentionally checks the chain's real `stablecoins` list
    (config.py), not tvl.STABLE_TOKEN_SETS — that set also contains
    WETH/WBTC/wrapped-native "anchor asset" addresses for TVL scoring
    purposes and is not a stablecoin set, despite the name.
    """
    from config import get_chain
    a = (addr or "").lower()
    return a in {s.lower() for s in get_chain().stablecoins}


def _verified_at_block(edge, block_number) -> bool:
    """DSS-WO-ENG-020 §4 invariant predicate: may this edge's stored exchange
    rate take part in a cross-protocol spread comparison?

    An edge qualifies ONLY when its provenance records a successful
    block-pinned read at exactly the triggering block: ``state_status ==
    "FRESH"`` AND ``state_block == block_number``. Those fields are
    maintained uniformly for native V2/V3 (Multicall3 path) and
    adapter-backed protocols (registry.refresh_pools_batched path) by
    ProtocolStateSynchronizer._stamp (FRESH at the read block) and
    graph.mark_pool_state (UNCERTAIN with read provenance CLEARED on partial
    failures and unpinned fallback reads), and persist through PoolCache.
    Edges that were never refreshed carry the ("UNKNOWN", 0) dataclass
    default; stale cache-loaded pools carry FRESH at an OLDER block — both
    fail this predicate, so a spread can never be computed from states
    verified at different blocks (or never verified at all). Block-number
    equality is the invariant's granularity; hash consistency is enforced
    upstream (the synchronizer stamps both fields from the same BlockContext).

    DSS-WO-ENG-020 §3 design decision B (strict freshness gating): the
    comparison set is restricted to verified pools instead of triggering
    detector-path refreshes — approach A (pair-scoped refresh) would add RPC
    round-trips to the synchronous block loop and would still need this same
    predicate to decide "verified at the triggering block", since an
    un-pinnable pool (adapter fallback, unsupported chain) ends UNCERTAIN
    regardless. Zero extra RPC; reuses the existing provenance layer.
    """
    try:
        bn = int(block_number)
    except (TypeError, ValueError):
        return False
    return edge.state_status == "FRESH" and edge.state_block == bn


class CrossProtocolDetector(BaseDetector):
    """Detect executable spot-price fragmentation across distinct pools."""
    name = "cross_proto"
    requires_touched_pools = True
    arb_kind = ArbKind.CROSS_DEX_SPREAD
    MIN_SPREAD_PCT = 0.15

    def on_block(self, block_number: int, extra_pairs: list[tuple[str, str]] | None = None,
                 check_anchors: bool = True) -> list[Opportunity]:
        """Anchor-pair fragmentation search, optionally supplemented (MI-102B).

        ``extra_pairs`` are the engine-supplied, TVL-ranked additional pairs
        from the shared RankedPairUniverse. They SUPPLEMENT the anchor pairs:
        every existing anchor pair is preserved, keys are normalized so
        opposite directions cannot duplicate a pair, and the total number of
        pair checks is capped at ``BoundedDiscoveryConfig.max_pair_checks``
        (MI-001A bounded design: 6 anchor pairs + 24 additional = 30 on
        chain 1). All venues of a pair are retrieved via
        all_edges_for_pair(); multi-venue pairs are never reduced to one
        representative pool.

        ``check_anchors`` (MI-102B-R1 §5): when the reactive invocation of
        this detector already checked the anchor pairs in the same block
        (touched pools present), the scheduled batch start passes
        ``check_anchors=False`` so each anchor pair is checked exactly once
        per block and the block-wide pair-check total stays within the
        30-pair budget.
        """
        out: list[Opportunity] = []
        chain = get_chain(self.chain_id)
        anchors = [chain.wrapped_native] + list(chain.stablecoins)
        budget = BoundedDiscoveryConfig().max_pair_checks
        seen: set[tuple[str, str]] = set()
        pair_list: list[tuple[str, str]] = []
        if check_anchors:
            for i, a in enumerate(anchors):
                for b in anchors[i + 1:]:
                    key = normalize_pair(a, b)
                    if key[0] == key[1] or key in seen:
                        continue
                    seen.add(key)
                    pair_list.append(key)
        for pair in extra_pairs or []:
            if len(pair_list) >= budget:
                break
            key = normalize_pair(*pair)
            if key[0] == key[1] or key in seen:
                continue
            seen.add(key)
            pair_list.append(key)
        for token_in, token_out in pair_list:
            edges = [e for e in self.graph.all_edges_for_pair(token_in, token_out)
                     if e.chain_id == self.chain_id and e.tvl_usd >= MIN_LIQUIDITY_USD
                     and e.token_in.lower() == token_in]
            # all_edges_for_pair() returns edges for the PAIR regardless
            # of direction -- a token_in->token_out rate and its
            # token_out->token_in reciprocal are NOT comparable
            # quantities (e.g. ~2000 USDC-per-WETH vs ~0.0005 WETH-per-
            # USDC), so without the token_in filter above, sorting by
            # raw exchange_rate below could pick one edge's forward rate
            # as "buy" and a DIFFERENT edge's reverse rate as "sell",
            # producing a nonsensical spread (confirmed: a constructed
            # test case produced a "420249900%" spread this way). This
            # was previously masked by a separate TokenGraph bug that
            # silently dropped one direction per pool from the pair
            # index entirely, so all_edges_for_pair() never actually
            # returned mixed directions in practice -- fixing that
            # storage bug exposed this one.
            # DSS-WO-ENG-020 §4 invariant: restrict the comparison set to
            # pools whose state is verified at exactly the triggering block
            # (approach B — strict freshness gating). A stale, uncertain,
            # never-refreshed or different-block exchange rate must never
            # take part in the spread; if fewer than two verified venues
            # remain, the comparison is skipped and nothing is emitted.
            edges = [e for e in edges if _verified_at_block(e, block_number)]
            if len(edges) < 2:
                continue
            edges.sort(key=lambda e: e.exchange_rate)
            buy, sell = edges[0], edges[-1]
            if buy.exchange_rate <= 0 or sell.exchange_rate <= 0:
                continue
            spread = (sell.exchange_rate / buy.exchange_rate - 1.0) * 100.0
            if spread < self.MIN_SPREAD_PCT:
                continue
            protocols = [buy.protocol, sell.protocol]
            supported, reason = execution_capability(protocols)
            out.append(self._opportunity(
                opp_type=OppType.CROSS_PROTOCOL,
                block_number=block_number,
                tokens=[token_in, token_out, token_in],
                pools=[buy.pool_address, sell.pool_address],
                dexes=[buy.dex_name, sell.dex_name],
                estimated_profit_ratio=spread / 100.0,
                estimated_profit_usd=0.0,
                confidence=0.65,
                metadata={
                    "arb_kind": self.arb_kind.value,
                    "buy_protocol": buy.protocol,
                    "sell_protocol": sell.protocol,
                    "buy_rate": buy.exchange_rate,
                    "sell_rate": sell.exchange_rate,
                    "spread_pct": spread,
                    "execution_supported": supported,
                    "execution_reason": reason,
                    "requires_exact_validation": supported,
                    # DSS-WO-ENG-020: both compared states were verified at
                    # exactly this block (see _verified_at_block).
                    "verified_state_block": int(block_number),
                },
            ))
        return out


class StableImbalanceDetector(BaseDetector):
    """Detect Curve-vs-AMM stablecoin imbalance; no generic spread logic."""
    name = "stable_imbalance"
    requires_touched_pools = True
    arb_kind = ArbKind.STABLE_IMBALANCE
    MIN_SPREAD_PCT = 0.10

    def on_block(self, block_number: int) -> list[Opportunity]:
        out: list[Opportunity] = []
        chain = get_chain(self.chain_id)
        stables = {x.lower() for x in chain.stablecoins}
        anchors = [chain.wrapped_native] + list(chain.stablecoins)
        seen: set[tuple[str, str]] = set()
        for i, a in enumerate(anchors):
            for b in anchors[i + 1:]:
                token_in, token_out = a.lower(), b.lower()
                if token_in not in stables and token_out not in stables:
                    continue
                key = tuple(sorted((token_in, token_out)))
                if key in seen:
                    continue
                seen.add(key)
                edges = [e for e in self.graph.all_edges_for_pair(token_in, token_out)
                         if e.chain_id == self.chain_id and e.token_in.lower() == token_in]
                # See the matching comment in CrossProtocolDetector above --
                # must restrict to one direction before comparing rates.
                # DSS-WO-ENG-020 §4 invariant: same freshness gate — the
                # Curve-vs-AMM comparison is also a cross-protocol spread, so
                # both states must be verified at the triggering block.
                edges = [e for e in edges if _verified_at_block(e, block_number)]
                curves = [e for e in edges if e.protocol == "curve"]
                amms = [e for e in edges if e.protocol != "curve"]
                if not curves or not amms:
                    continue
                curve = max(curves, key=lambda e: e.exchange_rate)
                amm = max(amms, key=lambda e: e.exchange_rate)
                if not curve.exchange_rate or not amm.exchange_rate:
                    continue
                spread = abs(curve.exchange_rate - amm.exchange_rate) / min(curve.exchange_rate, amm.exchange_rate) * 100.0
                if spread < self.MIN_SPREAD_PCT:
                    continue
                # Stablecoin imbalance has its own detector. Keep this detector
                # focused on generic cross-protocol price fragmentation.
                if _is_stable(token_in) and _is_stable(token_out):
                    continue
                supported, reason = execution_capability([curve.protocol, amm.protocol])
                out.append(self._opportunity(
                    opp_type=OppType.CROSS_PROTOCOL,
                    block_number=block_number,
                    tokens=[token_in, token_out, token_in],
                    pools=[curve.pool_address, amm.pool_address],
                    dexes=[curve.dex_name, amm.dex_name],
                    estimated_profit_ratio=spread / 100.0,
                    estimated_profit_usd=0.0,
                    confidence=0.70,
                    metadata={
                        "arb_kind": self.arb_kind.value,
                        "curve_pool": curve.pool_address,
                        "comparison_pool": amm.pool_address,
                        "spread_pct": spread,
                        "execution_supported": supported,
                        "execution_reason": reason,
                        "requires_exact_validation": supported,
                    },
                ))
        return out


# The two-detector compatibility facade class that used to live here was
# retired by DSS-WO-ENG-017 §3E: it had no production or public consumer —
# main.py registers CrossProtocolDetector and StableImbalanceDetector
# individually and the canonical engine owns orchestration. The two detector
# classes above are the canonical implementations and stay here.
