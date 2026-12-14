"""DSS-WO-ENG-020 — Cross-Protocol Pool-State Consistency (offline, focused).

Invariant (§4): a cross-protocol spread must never be calculated from pool
states that have not BOTH been verified against the same block. The detector
restricts its comparison set to edges whose provenance records a successful
block-pinned read at exactly the triggering block (``state_status == "FRESH"``
and ``state_block == block_number``) and skips the comparison otherwise.
Provenance is maintained uniformly for native V2/V3 (Multicall3) and
adapter-backed protocols (registry.refresh_pools_batched) by
ProtocolStateSynchronizer._stamp / graph.mark_pool_state and persists through
PoolCache. All tests are deterministic and offline — no RPC.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from block_information import (
    BlockContext, PoolStateChange, ProtocolStateSynchronizer,
)
from config import get_chain
from detectors.protocol_opportunities import (
    CrossProtocolDetector, StableImbalanceDetector, _verified_at_block,
)
from graph import PoolEdge, TokenGraph

CHAIN = get_chain()
WETH = CHAIN.wrapped_native.lower()
USDC = CHAIN.stablecoins[0].lower()

P_V2 = "0x" + "a1" * 20      # native uniswap_v2 pool
P_V3 = "0x" + "b2" * 20      # native uniswap_v3 pool
P_CURVE = "0x" + "c3" * 20   # adapter-backed curve pool
BLOCK = 1000

WETH_WEI = 10 ** 18
USDC_WEI = 10 ** 6


def _rate_wei(rate_usd: float) -> float:
    """WETH->USDC exchange rate in wei-per-wei (USDC-wei per WETH-wei)."""
    return rate_usd * USDC_WEI / WETH_WEI


def _edge(pool, protocol, t_in, t_out, *, rate_usd=2000.0, version=2,
          state_block=0, state_status="UNKNOWN", spot_rate=None) -> PoolEdge:
    """One directed edge. Rates for a pool are derived from one ``rate_usd``
    quote so every protocol type quotes the same direction consistently."""
    if t_in == WETH:                       # WETH -> USDC
        reserve_in, reserve_out = WETH_WEI, int(rate_usd * USDC_WEI)
        rate = _rate_wei(rate_usd)
    else:                                  # USDC -> WETH
        reserve_in, reserve_out = int(rate_usd * USDC_WEI), WETH_WEI
        rate = 1.0 / _rate_wei(rate_usd)
    kw = {}
    if spot_rate is not None:
        # adapter-backed: the adapter stores the per-direction spot rate
        kw["metadata"] = {"spot_rate": rate}
    sqrt = 0
    if version == 3:
        # token_in == pool_token0 (WETH): rate = (sqrt/2^96)^2
        base = _rate_wei(rate_usd) if t_in == WETH else 1.0 / _rate_wei(rate_usd)
        sqrt = int((2 ** 96) * math.sqrt(base))
    return PoolEdge(
        pool_address=pool, dex_name=protocol, token_in=t_in, token_out=t_out,
        reserve_in=reserve_in, reserve_out=reserve_out, fee_bps=0,
        version=version, sqrt_price_x96=sqrt, tvl_usd=50000.0,
        protocol=protocol, pool_token0=WETH, pool_token1=USDC,
        chain_id=1, state_block=state_block, state_status=state_status, **kw,
    )


def _pool(pool, protocol, *, rate_usd=2000.0, version=2, spot_rate=None,
          state_block=0, state_status="UNKNOWN") -> list[PoolEdge]:
    prov = dict(state_block=state_block, state_status=state_status)
    return [
        _edge(pool, protocol, WETH, USDC, rate_usd=rate_usd, version=version,
              spot_rate=spot_rate, **prov),
        _edge(pool, protocol, USDC, WETH, rate_usd=rate_usd, version=version,
              spot_rate=spot_rate, **prov),
    ]


def _graph(*pools: list[PoolEdge]) -> TokenGraph:
    g = TokenGraph(chain_id=1)
    for edges in pools:
        g.upsert_pool_edges(edges)
    return g


def _detector(graph) -> CrossProtocolDetector:
    return CrossProtocolDetector(MagicMock(), graph, MagicMock(), None, 1)


def _stable_detector(graph) -> StableImbalanceDetector:
    return StableImbalanceDetector(MagicMock(), graph, MagicMock(), None, 1)


def _ctx(block_number: int) -> BlockContext:
    return BlockContext(
        chain_id=1, number=block_number, block_hash="0x" + "11" * 32,
        parent_hash="", timestamp=0,
        state_changes=[
            PoolStateChange(1, block_number, "0x" + "11" * 32, addr.lower(),
                            "uniswap_v2", "Sync", "", 0, False, False)
            for addr in (P_V2, P_V3, P_CURVE)
        ],
    )


# ── helper predicate ─────────────────────────────────────────────────────────

def test_0_verified_at_block_predicate():
    e = _pool(P_V2, "uniswap_v2", state_block=BLOCK, state_status="FRESH")[0]
    assert _verified_at_block(e, BLOCK) is True
    assert _verified_at_block(e, BLOCK + 1) is False       # different block
    stale = _pool(P_V2, "uniswap_v2", state_block=BLOCK - 5,
                  state_status="FRESH")[0]
    assert _verified_at_block(stale, BLOCK) is False       # stale
    uncertain = _pool(P_V2, "uniswap_v2", state_status="UNCERTAIN")[0]
    assert _verified_at_block(uncertain, BLOCK) is False   # provenance cleared
    unknown = _pool(P_V2, "uniswap_v2")[0]                 # never refreshed
    assert _verified_at_block(unknown, BLOCK) is False
    assert _verified_at_block(unknown, None) is False


# ── §5 required cases 1-4 ────────────────────────────────────────────────────

def test_1_same_block_verification_permits_comparison():
    """Both compared pools verified at the triggering block → comparison
    permitted, candidate emitted with the verification recorded."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0,
                     state_block=BLOCK, state_status="FRESH"),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK, state_status="FRESH"))
    out = _detector(g).on_block(BLOCK)
    assert len(out) == 1
    meta = out[0].metadata
    assert meta["verified_state_block"] == BLOCK
    assert meta["spread_pct"] > CrossProtocolDetector.MIN_SPREAD_PCT


def test_2_one_current_one_older_block_comparison_is_skipped():
    """One pool refreshed at the triggering block, the other FRESH from an
    older block → the comparison is skipped; no opportunity is emitted."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0,
                     state_block=BLOCK, state_status="FRESH"),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK - 5, state_status="FRESH"))
    assert _detector(g).on_block(BLOCK) == []


def test_3_both_stale_comparison_is_skipped():
    """Both pools last verified at an older block → skipped."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0,
                     state_block=BLOCK - 10, state_status="FRESH"),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK - 5, state_status="FRESH"))
    assert _detector(g).on_block(BLOCK) == []


def test_4_uncertain_or_missing_provenance_is_skipped():
    """One pool UNCERTAIN (partial-failure provenance, read block cleared) or
    never-refreshed UNKNOWN → skipped either way."""
    # UNCERTAIN (state_block cleared to 0 by mark_pool_state)
    g1 = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0,
                      state_block=BLOCK, state_status="FRESH"),
                _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                      state_status="UNCERTAIN"))
    assert _detector(g1).on_block(BLOCK) == []
    # UNKNOWN default (never refreshed)
    g2 = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0,
                      state_block=BLOCK, state_status="FRESH"),
                _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3))
    assert _detector(g2).on_block(BLOCK) == []


# ── §5 case 5: partial refresh failure → affected comparisons skipped ────────

def test_5_partial_refresh_failure_marks_uncertain_and_comparison_is_skipped():
    """The production partial-failure path: the pinned Multicall3 batch
    refreshes pool A but leaves pool B out → the synchronizer marks B
    UNCERTAIN (read provenance cleared) in the graph, and the detector skips
    the A-vs-B comparison at that block."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0,
                     state_block=BLOCK - 1, state_status="FRESH"),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK - 1, state_status="FRESH"))
    sync = ProtocolStateSynchronizer(MagicMock(), g, None)
    ctx = _ctx(BLOCK)

    def _partial_multicall(w3, graph, cache, addresses, *, block_identifier=None):
        # emulate a per-call failure for P_V3: only P_V2 completes
        return {P_V2}

    with patch("block_information.multicall3_bulk_refresh", _partial_multicall):
        refreshed = sync.refresh(ctx)
    assert refreshed == {P_V2}

    # A: truthfully FRESH at the pinned block; B: UNCERTAIN, provenance cleared
    for e in g.get_edges_for_pool(P_V2):
        assert e.state_status == "FRESH" and e.state_block == BLOCK
    for e in g.get_edges_for_pool(P_V3):
        assert e.state_status == "UNCERTAIN" and e.state_block == 0
        assert e.state_source == "multicall_incomplete"

    assert _detector(g).on_block(BLOCK) == []          # comparison skipped


# ── §5 cases 6-7: protocol combinations ──────────────────────────────────────

def test_6_native_v2_v3_combination():
    """Native V2 pool vs native V3 pool, both verified at the block →
    comparison permitted across the native combination."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0,
                     state_block=BLOCK, state_status="FRESH"),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK, state_status="FRESH"))
    out = _detector(g).on_block(BLOCK)
    assert len(out) == 1
    protocols = {out[0].metadata["buy_protocol"], out[0].metadata["sell_protocol"]}
    assert protocols == {"uniswap_v2", "uniswap_v3"}


def test_7_native_and_adapter_backed_combination():
    """Native V2 pool vs adapter-backed Curve pool (spot-rate pricing), both
    verified at the block → comparison permitted across the adapter boundary."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0,
                     state_block=BLOCK, state_status="FRESH"),
               _pool(P_CURVE, "curve", rate_usd=2050.0, spot_rate=True,
                     state_block=BLOCK, state_status="FRESH"))
    out = _detector(g).on_block(BLOCK)
    assert len(out) == 1
    protocols = {out[0].metadata["buy_protocol"], out[0].metadata["sell_protocol"]}
    assert protocols == {"uniswap_v2", "curve"}


# ── §5 case 8: successful block-pinned refresh updates provenance ────────────

def test_8_successful_pinned_refresh_updates_provenance_and_permits_comparison():
    """A successful pinned refresh of BOTH pair pools stamps FRESH at the
    context block with the context hash and the on-chain source, and the
    detector then permits the comparison."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0,
                     state_block=BLOCK - 1, state_status="FRESH"),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK - 1, state_status="FRESH"))
    sync = ProtocolStateSynchronizer(MagicMock(), g, None)
    ctx = _ctx(BLOCK)

    with patch("block_information.multicall3_bulk_refresh",
               lambda w3, graph, cache, addresses, *, block_identifier=None:
               set(addresses)):
        refreshed = sync.refresh(ctx)
    assert refreshed == {P_V2, P_V3}

    for addr, proto in ((P_V2, "uniswap_v2"), (P_V3, "uniswap_v3")):
        for e in g.get_edges_for_pool(addr):
            assert e.state_status == "FRESH"
            assert e.state_block == BLOCK
            assert e.state_block_hash == ctx.block_hash
            assert e.state_source == f"onchain:{proto}:block_log"

    out = _detector(g).on_block(BLOCK)
    assert len(out) == 1
    assert out[0].metadata["verified_state_block"] == BLOCK


# ── invariant applied to the other cross-protocol spread path ────────────────

def test_9_stable_imbalance_spread_is_gated_too():
    """StableImbalanceDetector compares a Curve pool against a non-Curve AMM —
    also a cross-protocol spread, so the same invariant applies: stale AMM
    state → skipped; both verified → emitted."""
    stale = _pool(P_V2, "uniswap_v2", rate_usd=2000.0,
                  state_block=BLOCK - 3, state_status="FRESH")
    curve_fresh = _pool(P_CURVE, "curve", rate_usd=2050.0, spot_rate=True,
                        state_block=BLOCK, state_status="FRESH")
    v2_fresh = _pool(P_V2, "uniswap_v2", rate_usd=2000.0,
                     state_block=BLOCK, state_status="FRESH")

    g1 = _graph(curve_fresh, stale)
    assert _stable_detector(g1).on_block(BLOCK) == []          # stale AMM skipped

    g2 = _graph(curve_fresh, v2_fresh)
    out = _stable_detector(g2).on_block(BLOCK)
    assert len(out) == 1
    assert out[0].opp_type.value == "CROSS_PROTOCOL"
