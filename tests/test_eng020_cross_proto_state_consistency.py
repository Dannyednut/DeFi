"""DSS-WO-ENG-020-R2 — Pair-scoped same-block state verification (offline).

Invariant: a cross-protocol spread must never be calculated from pool states
that have not BOTH been verified against the current BlockContext (block
number AND block hash). The detectors collect the union of selected
candidate-pair venue addresses, refresh exactly those not already verified
against the context through ONE ProtocolStateSynchronizer.refresh_by_addresses()
invocation (Multicall3 chunking for V2/V3, adapter batching for the rest),
and compare only pools whose provenance then records FRESH at the context
number+hash. A missing context disables comparison entirely — no silent
stored-price fallback. All RPC and adapter responses are mocked; no live
provider sessions.

DSS-WO-ENG-020-R3 adds the refreshed-price regressions (test_11 / test_12):
the pinned selected-set refresh must APPLY the freshly read state (new
reserves / spot rates), and the emitted candidate must be priced from the
refreshed values — failing if a refresh merely stamps the previous stored
values FRESH without applying the new state.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from block_information import (
    BlockContext, PoolStateChange, ProtocolStateSynchronizer,
)
from config import get_chain
from detectors.protocol_opportunities import (
    CrossProtocolDetector, StableImbalanceDetector, _verified_in_context,
)
from graph import PoolEdge, TokenGraph

CHAIN = get_chain()
WETH = CHAIN.wrapped_native.lower()
USDC = CHAIN.stablecoins[0].lower()

P_V2 = "0x" + "a1" * 20      # native uniswap_v2 pool
P_V3 = "0x" + "b2" * 20      # native uniswap_v3 pool
P_CURVE = "0x" + "c3" * 20   # adapter-backed curve pool
BLOCK = 1000
HASH_N = "0x" + "11" * 32    # canonical hash of block N
OLD_HASH = "0x" + "99" * 32  # hash of some earlier block

WETH_WEI = 10 ** 18
USDC_WEI = 10 ** 6


def _rate_wei(rate_usd: float) -> float:
    """WETH->USDC exchange rate in wei-per-wei (USDC-wei per WETH-wei)."""
    return rate_usd * USDC_WEI / WETH_WEI


def _edge(pool, protocol, t_in, t_out, *, rate_usd=2000.0, version=2,
          state_block=0, state_status="UNKNOWN", state_block_hash="",
          spot_rate=None) -> PoolEdge:
    """One directed edge. Rates for a pool derive from one ``rate_usd`` quote
    so every protocol type quotes the same direction consistently."""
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
        # sqrt_price_x96 encodes the POOL price (token1-wei per token0-wei,
        # direction-independent): PoolEdge.exchange_rate derives it once and
        # inverts per edge direction. Encoding a per-direction base here
        # mispriced one direction by the square of the rate (R3 fixture fix).
        base = _rate_wei(rate_usd)
        sqrt = int((2 ** 96) * math.sqrt(base))
    return PoolEdge(
        pool_address=pool, dex_name=protocol, token_in=t_in, token_out=t_out,
        reserve_in=reserve_in, reserve_out=reserve_out, fee_bps=0,
        version=version, sqrt_price_x96=sqrt, tvl_usd=50000.0,
        protocol=protocol, pool_token0=WETH, pool_token1=USDC,
        chain_id=1, state_block=state_block, state_block_hash=state_block_hash,
        state_status=state_status, **kw,
    )


def _pool(pool, protocol, *, rate_usd=2000.0, version=2, spot_rate=None,
          t_out_override=None, state_block=0, state_status="UNKNOWN",
          state_block_hash="") -> list[PoolEdge]:
    prov = dict(state_block=state_block, state_status=state_status,
                state_block_hash=state_block_hash)
    other = t_out_override or USDC
    return [
        _edge(pool, protocol, WETH, other, rate_usd=rate_usd, version=version,
              spot_rate=spot_rate, **prov),
        _edge(pool, protocol, other, WETH, rate_usd=rate_usd, version=version,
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


def _ctx(block_number: int = BLOCK, block_hash: str = HASH_N) -> BlockContext:
    return BlockContext(chain_id=1, number=block_number, block_hash=block_hash,
                        parent_hash="", timestamp=0)


def _pin(block_hash: str = HASH_N) -> dict:
    """DSS-WO-ENG-020-R4: the EIP-1898 exact-hash identifier every pinned
    refresh read must carry — the read is served from (or rejected against)
    exactly this block, never merely the height."""
    return {"blockHash": block_hash, "requireCanonical": True}


class _Recorder:
    """Records multicall3 / adapter refresh invocations (addresses + pin).

    ``new_state`` optionally models the value-application half of a real
    pinned refresh: ``multicall3_bulk_refresh`` / ``refresh_pools_batched``
    do not merely report completion — they fetch the contract state at the
    pinned block and UPSERT the fresh reserves/spot rates into the graph
    BEFORE the synchronizer stamps provenance on top (DSS-WO-ENG-020-R3).
    Each entry maps pool address -> (protocol, rate_usd, version, spot_rate).
    """

    def __init__(self, done=None, fail_unpinned=False, raise_exc=None,
                 new_state=None):
        self.calls: list[set[str]] = []
        self.pins: list = []
        self.done = {a.lower() for a in (done or ())}
        self.fail_unpinned = fail_unpinned
        self.raise_exc = raise_exc
        self.new_state = new_state or {}

    def _apply(self, graph, low):
        for pool, (protocol, rate, version, spot) in self.new_state.items():
            if pool in low:
                graph.upsert_pool_edges(
                    _pool(pool, protocol, rate_usd=rate, version=version,
                          spot_rate=True if spot else None))

    def multicall(self, w3, graph, cache, addresses, chunk_size=300, *,
                  block_identifier=None):
        low = {a.lower() for a in addresses}
        self.calls.append(low)
        self.pins.append(block_identifier)
        if self.raise_exc is not None:
            raise self.raise_exc
        self._apply(graph, low)
        return {a for a in self.done if a in low}

    def adapter(self, w3, graph, cache, addresses, *, block_identifier=None):
        low = {a.lower() for a in addresses}
        self.calls.append(low)
        self.pins.append(block_identifier)
        if self.raise_exc is not None:
            raise self.raise_exc
        self._apply(graph, low)
        if self.fail_unpinned:
            return set(), {a for a in self.done if a in low}
        return {a for a in self.done if a in low}, set()


# ── predicate unit table (R2 §5 case 8 included) ─────────────────────────────

def test_0_verified_in_context_predicate():
    ctx = _ctx()
    fresh = _pool(P_V2, "uniswap_v2", state_block=BLOCK, state_status="FRESH",
                  state_block_hash=HASH_N)[0]
    assert _verified_in_context(fresh, ctx) is True
    assert _verified_in_context(fresh, None) is False          # no context
    older = _pool(P_V2, "uniswap_v2", state_block=BLOCK - 5,
                  state_status="FRESH", state_block_hash=OLD_HASH)[0]
    assert _verified_in_context(older, ctx) is False           # older block
    # same block number, different block hash (reorged sibling) → NOT verified
    wrong_hash = _pool(P_V2, "uniswap_v2", state_block=BLOCK,
                       state_status="FRESH", state_block_hash="0x" + "22" * 32)[0]
    assert _verified_in_context(wrong_hash, ctx) is False
    uncertain = _pool(P_V2, "uniswap_v2", state_status="UNCERTAIN")[0]
    assert _verified_in_context(uncertain, ctx) is False       # provenance cleared
    unknown = _pool(P_V2, "uniswap_v2")[0]                     # never refreshed
    assert _verified_in_context(unknown, ctx) is False


# ── R2 §5 cases 1+2: selected refresh rescues the untouched venue; verified
#    pools are not refreshed again ────────────────────────────────────────────

def test_1_touched_pool_bring_untouched_venue_to_current_block():
    """Pool A is touched and refreshed at block N; pool B was last read at
    N-1 and simply did not change. The selected refresh brings B to N and
    the real spread is then emitted. A (already verified at N) is NOT
    refreshed again."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK,
                     state_status="FRESH", state_block_hash=HASH_N),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK - 1, state_status="FRESH",
                     state_block_hash=OLD_HASH))
    rec = _Recorder(done={P_V3})
    with patch("block_information.multicall3_bulk_refresh", rec.multicall):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())
    # only the not-yet-verified pool was selected for the selected-set refresh
    assert rec.calls == [{P_V3}]
    assert rec.pins == [_pin()]
    assert len(out) == 1
    meta = out[0].metadata
    assert meta["verified_state_block"] == BLOCK
    assert meta["verified_state_block_hash"] == HASH_N
    assert meta["spread_pct"] > CrossProtocolDetector.MIN_SPREAD_PCT
    # B's refreshed provenance is the context's
    for e in g.get_edges_for_pool(P_V3):
        assert e.state_status == "FRESH"
        assert e.state_block == BLOCK
        assert e.state_block_hash == HASH_N


def test_2_already_verified_pools_are_not_refreshed():
    """Both venues already verified at the current number AND hash → no
    refresh invocation at all; the comparison still runs."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK,
                     state_status="FRESH", state_block_hash=HASH_N),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK, state_status="FRESH",
                     state_block_hash=HASH_N))
    rec = _Recorder()
    with patch("block_information.multicall3_bulk_refresh", rec.multicall):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())
    assert rec.calls == []                       # nothing to bring forward
    assert len(out) == 1
    assert out[0].metadata["verified_state_block"] == BLOCK
    assert out[0].metadata["verified_state_block_hash"] == HASH_N


def test_3_pairs_deduplicated_into_one_selected_set_refresh():
    """Two candidate pairs (WETH/USDC and WETH/USDT) share no venues: all
    relevant pool addresses are gathered as ONE deduplicated union and
    refreshed in ONE selected-set invocation — not one RPC batch per pair."""
    P_V2B = "0x" + "d4" * 20
    usdt = CHAIN.stablecoins[1].lower()
    g = _graph(
        _pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK - 1,
              state_status="FRESH", state_block_hash=OLD_HASH),
        _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
              state_block=BLOCK - 1, state_status="FRESH",
              state_block_hash=OLD_HASH),
        _pool(P_V2B, "uniswap_v2", rate_usd=2100.0, state_block=BLOCK - 1,
              state_status="FRESH", state_block_hash=OLD_HASH),
        _pool("0x" + "e5" * 20, "uniswap_v2", rate_usd=2000.0,
              t_out_override=usdt, state_block=BLOCK - 1, state_status="FRESH",
              state_block_hash=OLD_HASH),
        _pool("0x" + "f6" * 20, "uniswap_v2", rate_usd=2050.0,
              t_out_override=usdt, state_block=BLOCK - 1, state_status="FRESH",
              state_block_hash=OLD_HASH),
    )
    expected_union = {P_V2, P_V3, P_V2B, "0x" + "e5" * 20, "0x" + "f6" * 20}
    rec = _Recorder(done=expected_union)
    with patch("block_information.multicall3_bulk_refresh", rec.multicall):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())
    assert len(rec.calls) == 1, "one selected-set refresh, not one per pair"
    assert rec.calls[0] == expected_union, "unique addresses, deduplicated"
    assert rec.pins == [_pin()]
    # both candidate pairs emitted from the single deduplicated refresh
    assert len(out) == 2


# ── R2 §5 cases 4+5: protocol combinations after pinned refresh ──────────────

def test_4_native_v2_v3_combination_after_selected_refresh():
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK - 1,
                     state_status="FRESH", state_block_hash=OLD_HASH),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK - 1, state_status="FRESH",
                     state_block_hash=OLD_HASH))
    rec = _Recorder(done={P_V2, P_V3})
    with patch("block_information.multicall3_bulk_refresh", rec.multicall):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())
    assert len(out) == 1
    protocols = {out[0].metadata["buy_protocol"], out[0].metadata["sell_protocol"]}
    assert protocols == {"uniswap_v2", "uniswap_v3"}


def test_5_native_and_adapter_backed_combination_after_pinned_refresh():
    """Native V2 pool + adapter-backed Curve pool (spot-rate pricing): the
    single selected-set refresh splits internally into the Multicall3 and
    adapter-batched paths; both pools then compare at the context block."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK - 1,
                     state_status="FRESH", state_block_hash=OLD_HASH),
               _pool(P_CURVE, "curve", rate_usd=2050.0, spot_rate=True,
                     state_block=BLOCK - 1, state_status="FRESH",
                     state_block_hash=OLD_HASH))
    rec = _Recorder(done={P_V2, P_CURVE})
    with patch("block_information.multicall3_bulk_refresh", rec.multicall), \
         patch("registry.refresh_pools_batched", rec.adapter):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())
    # one refresh_by_addresses invocation, split once per protocol class
    assert len(rec.calls) == 2
    assert {next(iter(c)) for c in rec.calls} == {P_V2, P_CURVE}
    assert all(p == _pin() for p in rec.pins)
    assert len(out) == 1
    protocols = {out[0].metadata["buy_protocol"], out[0].metadata["sell_protocol"]}
    assert protocols == {"uniswap_v2", "curve"}
    assert out[0].metadata["verified_state_block_hash"] == HASH_N


# ── R2 §5 case 6: adapter provenance after successful pinned refresh ─────────

def test_6_adapter_pool_receives_full_pinned_provenance():
    """An adapter-backed pool successfully refreshed at the supplied context
    receives FRESH + context block number + context block hash provenance
    (stamped by the reused synchronizer, same fields as native pools)."""
    g = _graph(_pool(P_CURVE, "curve", rate_usd=2050.0, spot_rate=True,
                     state_block=BLOCK - 1, state_status="FRESH",
                     state_block_hash=OLD_HASH))
    ctx = _ctx()
    sync = ProtocolStateSynchronizer(MagicMock(), g, None)
    rec = _Recorder(done={P_CURVE})
    with patch("registry.refresh_pools_batched", rec.adapter):
        refreshed = sync.refresh_by_addresses({P_CURVE}, ctx)
    assert refreshed == {P_CURVE}
    assert rec.pins == [_pin()]
    for e in g.get_edges_for_pool(P_CURVE):
        assert e.state_status == "FRESH"
        assert e.state_block == BLOCK
        assert e.state_block_hash == HASH_N
        assert e.state_source == "onchain:curve:block_log"


# ── R2 §5 case 7: partial refresh failure excludes the affected pool ─────────

def test_7_partial_multicall_failure_excludes_affected_comparison():
    """The Multicall3 selected refresh completes pool A but leaves pool B
    out → the synchronizer marks B UNCERTAIN (provenance cleared) and the
    A-vs-B comparison is skipped; nothing is emitted."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK - 1,
                     state_status="FRESH", state_block_hash=OLD_HASH),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK - 1, state_status="FRESH",
                     state_block_hash=OLD_HASH))
    rec = _Recorder(done={P_V2})                 # P_V3's per-call read fails
    with patch("block_information.multicall3_bulk_refresh", rec.multicall):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())
    assert out == []
    for e in g.get_edges_for_pool(P_V3):
        assert e.state_status == "UNCERTAIN"
        assert e.state_block == 0
        assert e.state_source == "multicall_incomplete"


def test_7b_adapter_unpinned_fallback_excludes_pool_too():
    """Adapter refresh that only completes as an unpinned latest-state read
    must not pass the gate either: the pool ends UNCERTAIN and the
    comparison is skipped."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK,
                     state_status="FRESH", state_block_hash=HASH_N),
               _pool(P_CURVE, "curve", rate_usd=2050.0, spot_rate=True,
                     state_block=BLOCK - 1, state_status="FRESH",
                     state_block_hash=OLD_HASH))
    rec = _Recorder(done={P_CURVE}, fail_unpinned=True)
    with patch("registry.refresh_pools_batched", rec.adapter):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())
    assert out == []
    for e in g.get_edges_for_pool(P_CURVE):
        assert e.state_status == "UNCERTAIN"
        assert e.state_source == "adapter_fallback_unpinned"


# ── R2 §5 case 9: missing context disables comparison entirely ───────────────

def test_9_missing_context_never_compares_stored_prices():
    """Without the caller's BlockContext (or with a hash-less context) the
    detector must not compare stored pool prices — and must not refresh."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK,
                     state_status="FRESH", state_block_hash=HASH_N),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK, state_status="FRESH",
                     state_block_hash=HASH_N))
    rec = _Recorder()
    with patch("block_information.multicall3_bulk_refresh", rec.multicall):
        assert _detector(g).on_block(BLOCK) == []              # no context
        assert _detector(g).on_block(BLOCK, block_context=None) == []
        # hash-less context cannot verify anything either
        assert _detector(g).on_block(BLOCK, block_context=_ctx(block_hash="")) == []
    assert rec.calls == []                        # no refresh was attempted


# ── R2 §5 case 10: StableImbalanceDetector same behavior + metadata ──────────

def test_10_stable_imbalance_selected_refresh_and_metadata():
    """Curve-vs-AMM: both pools stale at N-1 → the selected refresh brings
    both to N and the candidate carries the truthful verification metadata;
    a partial adapter failure excludes the comparison; missing context
    disables it entirely."""
    curve = _pool(P_CURVE, "curve", rate_usd=2050.0, spot_rate=True,
                  state_block=BLOCK - 1, state_status="FRESH",
                  state_block_hash=OLD_HASH)
    amm = _pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK - 1,
                state_status="FRESH", state_block_hash=OLD_HASH)
    g = _graph(curve, amm)
    rec = _Recorder(done={P_V2, P_CURVE})
    with patch("block_information.multicall3_bulk_refresh", rec.multicall), \
         patch("registry.refresh_pools_batched", rec.adapter):
        out = _stable_detector(g).on_block(BLOCK, block_context=_ctx())
    assert len(out) == 1
    meta = out[0].metadata
    assert meta["verified_state_block"] == BLOCK
    assert meta["verified_state_block_hash"] == HASH_N
    assert out[0].opp_type.value == "CROSS_PROTOCOL"
    # deduplicated selected set: AMM via multicall path, curve via adapter
    assert rec.calls == [{P_V2}, {P_CURVE}]

    # partial failure: curve's adapter refresh fails entirely → skip
    g2 = _graph(curve, amm)
    rec2 = _Recorder(done=set(), raise_exc=RuntimeError("adapter down"))
    with patch("block_information.multicall3_bulk_refresh", rec2.multicall), \
         patch("registry.refresh_pools_batched", rec2.adapter):
        out2 = _stable_detector(g2).on_block(BLOCK, block_context=_ctx())
    assert out2 == []

    # missing context → no comparison
    g3 = _graph(curve, amm)
    assert _stable_detector(g3).on_block(BLOCK) == []


# ── DSS-WO-ENG-020-R3: refreshed-price regressions ───────────────────────────
# The selected-set refresh must not only re-verify provenance — it must APPLY
# the state read at the pinned block, and the emitted candidate must be priced
# from that refreshed state. Both tests below assert exact rates/spreads
# derived from the NEW block-N quote; they fail if a refresh merely stamps the
# previous stored values FRESH, or if the detector compares pre-refresh edges.

def test_11_refreshed_price_is_used_not_previous_stored_price():
    """Native V2/V3: Pool A is verified at block N; Pool B carries an OLDER
    stored price from N-1. The selected-set refresh reads B's contract state
    AT N — which has MOVED (2050 → 2500 USDC per WETH) — and the emitted
    candidate must be priced from the refreshed state, not from B's previous
    stored price."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK,
                     state_status="FRESH", state_block_hash=HASH_N),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK - 1, state_status="FRESH",
                     state_block_hash=OLD_HASH))
    # premise: B's stored graph state IS the old N-1 quote
    for e in g.get_edges_for_pool(P_V3):
        assert e.state_block == BLOCK - 1
        assert e.state_block_hash == OLD_HASH

    # the pinned block-N Multicall3 read of B applies the MOVED state
    rec = _Recorder(done={P_V3},
                    new_state={P_V3: ("uniswap_v3", 2500.0, 3, False)})
    with patch("block_information.multicall3_bulk_refresh", rec.multicall):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())

    assert rec.calls == [{P_V3}], "only the stale venue is selected for refresh"
    assert rec.pins == [_pin()]
    assert len(out) == 1
    meta = out[0].metadata
    # the detector compares the USDC->WETH direction (normalized pair key);
    # rates: A (verified at N, unchanged 2000) vs B (refreshed 2500)
    expected_sell = 1.0 / _rate_wei(2000.0)
    expected_buy = 1.0 / _rate_wei(2500.0)
    # spread from the REFRESHED quote is 25% — from the stored N-1 quote it
    # would be ~2.44%; the exact-value assertions reject the stale price.
    assert meta["spread_pct"] == pytest.approx(25.0, rel=1e-6)
    assert meta["buy_protocol"] == "uniswap_v3"
    assert meta["sell_protocol"] == "uniswap_v2"
    assert meta["buy_rate"] == pytest.approx(expected_buy, rel=1e-6)
    assert meta["sell_rate"] == pytest.approx(expected_sell, rel=1e-6)
    assert meta["verified_state_block"] == BLOCK
    assert meta["verified_state_block_hash"] == HASH_N
    # the graph itself holds the APPLIED refreshed values under FRESH@N@hash
    for e in g.get_edges_for_pool(P_V3):
        assert e.state_status == "FRESH"
        assert e.state_block == BLOCK
        assert e.state_block_hash == HASH_N
        new_rate = _rate_wei(2500.0) if e.token_in == WETH else 1.0 / _rate_wei(2500.0)
        assert e.exchange_rate == pytest.approx(new_rate, rel=1e-6)


def test_12_adapter_refreshed_price_is_used_not_previous_stored_price():
    """Adapter-backed equivalent (Curve spot-rate pricing): Pool A (native
    V2) verified at N; the adapter pool carries an older stored spot rate
    from N-1; the pinned adapter refresh applies the moved block-N spot rate
    and the candidate is priced from the refreshed value. Uses the existing
    adapter fixture — no new infrastructure."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK,
                     state_status="FRESH", state_block_hash=HASH_N),
               _pool(P_CURVE, "curve", rate_usd=2050.0, spot_rate=True,
                     state_block=BLOCK - 1, state_status="FRESH",
                     state_block_hash=OLD_HASH))
    for e in g.get_edges_for_pool(P_CURVE):
        assert e.state_block == BLOCK - 1
    rec = _Recorder(done={P_CURVE},
                    new_state={P_CURVE: ("curve", 2400.0, 2, True)})
    with patch("registry.refresh_pools_batched", rec.adapter):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())

    # A is already verified at N — only the stale adapter pool is selected
    assert rec.calls == [{P_CURVE}]
    assert rec.pins == [_pin()]
    assert len(out) == 1
    meta = out[0].metadata
    expected_sell = 1.0 / _rate_wei(2000.0)
    expected_buy = 1.0 / _rate_wei(2400.0)
    # refreshed quote: 2400 vs 2000 = 20%; the stored N-1 quote would be ~2.44%
    assert meta["spread_pct"] == pytest.approx(20.0, rel=1e-6)
    assert meta["buy_protocol"] == "curve"
    assert meta["sell_protocol"] == "uniswap_v2"
    assert meta["buy_rate"] == pytest.approx(expected_buy, rel=1e-6)
    assert meta["sell_rate"] == pytest.approx(expected_sell, rel=1e-6)
    assert meta["verified_state_block"] == BLOCK
    assert meta["verified_state_block_hash"] == HASH_N
    for e in g.get_edges_for_pool(P_CURVE):
        assert e.state_status == "FRESH"
        assert e.state_block == BLOCK
        assert e.state_block_hash == HASH_N
        assert e.state_source == "onchain:curve:block_log"
        new_spot = _rate_wei(2400.0) if e.token_in == WETH else 1.0 / _rate_wei(2400.0)
        assert e.exchange_rate == pytest.approx(new_spot, rel=1e-6)


# ── DSS-WO-ENG-020-R4: exact block-hash-pinned reads ─────────────────────────
# A FRESH stamp may only claim the context hash when the underlying read was
# demonstrably served at that exact hash (EIP-1898 {"blockHash",
# "requireCanonical": True}), not merely at the same height. web3.py 6.20.4
# passes the dict identifier verbatim to eth_call (probed offline); a reorged
# sibling at the same height, a pruned header, or an EIP-1898-incapable
# provider fails the read, and the existing partial-failure paths mark the
# pool UNCERTAIN (fail closed) instead of stamping the original hash.

def test_13_native_multicall_receives_exact_block_hash_identifier():
    """The native Multicall3 selected-set refresh must receive the context's
    exact block-hash identifier — detector level and synchronizer level."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK,
                     state_status="FRESH", state_block_hash=HASH_N),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK - 1, state_status="FRESH",
                     state_block_hash=OLD_HASH))
    rec = _Recorder(done={P_V3})
    with patch("block_information.multicall3_bulk_refresh", rec.multicall):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())
    assert rec.calls == [{P_V3}]
    assert rec.pins == [_pin()], "read pinned to the exact context hash"
    assert rec.pins[0]["blockHash"] == HASH_N
    assert rec.pins[0]["requireCanonical"] is True
    assert len(out) == 1

    # synchronizer level: refresh_by_addresses passes the same identifier
    sync = ProtocolStateSynchronizer(MagicMock(), g, None)
    rec2 = _Recorder(done={P_V3})
    with patch("block_information.multicall3_bulk_refresh", rec2.multicall):
        sync.refresh_by_addresses({P_V3}, _ctx())
    assert rec2.pins == [_pin()]


def test_14_adapter_refresh_receives_exact_block_hash_identifier():
    """The adapter-batched refresh (registry.refresh_pools_batched →
    multicall3_bulk_refresh_adapters) receives the same exact block-hash
    identifier as the native path."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK,
                     state_status="FRESH", state_block_hash=HASH_N),
               _pool(P_CURVE, "curve", rate_usd=2050.0, spot_rate=True,
                     state_block=BLOCK - 1, state_status="FRESH",
                     state_block_hash=OLD_HASH))
    rec = _Recorder(done={P_CURVE})
    with patch("registry.refresh_pools_batched", rec.adapter):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())
    assert rec.calls == [{P_CURVE}]
    assert rec.pins == [_pin()], "adapter read pinned to the exact context hash"
    assert rec.pins[0]["requireCanonical"] is True
    assert len(out) == 1


def test_15_hash_pinned_read_failures_never_claim_context_hash():
    """A read that cannot be served at the exact context hash (reorged
    sibling at the same height, pruned header, or EIP-1898-incapable
    provider) must never be stamped FRESH with the original context hash:
    the pool ends UNCERTAIN with cleared provenance and the comparison is
    skipped — for the native Multicall3 path and the adapter path alike."""
    amm = _pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK,
                state_status="FRESH", state_block_hash=HASH_N)
    stale = _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                  state_block=BLOCK - 1, state_status="FRESH",
                  state_block_hash=OLD_HASH)

    # native: the provider rejects the hash-pinned aggregate3 batch
    g = _graph(amm, stale)
    rec = _Recorder(done=set(), raise_exc=ValueError(
        "header not found — block hash is non-canonical at this height"))
    with patch("block_information.multicall3_bulk_refresh", rec.multicall):
        out = _detector(g).on_block(BLOCK, block_context=_ctx())
    assert rec.pins == [_pin()], "the EXACT hash was requested and rejected"
    assert out == []
    for e in g.get_edges_for_pool(P_V3):
        assert e.state_status == "UNCERTAIN"
        assert e.state_block == 0
        assert e.state_block_hash == ""
        assert e.state_source == "multicall_error:ValueError"
    # A's verified provenance is untouched by B's failed refresh
    for e in g.get_edges_for_pool(P_V2):
        assert e.state_status == "FRESH"
        assert e.state_block_hash == HASH_N

    # adapter: the same rejection in the adapter-batched path
    g2 = _graph(amm, _pool(P_CURVE, "curve", rate_usd=2050.0, spot_rate=True,
                           state_block=BLOCK - 1, state_status="FRESH",
                           state_block_hash=OLD_HASH))
    rec2 = _Recorder(done=set(), raise_exc=ValueError("header not found"))
    with patch("registry.refresh_pools_batched", rec2.adapter):
        out2 = _detector(g2).on_block(BLOCK, block_context=_ctx())
    assert rec2.pins == [_pin()]
    assert out2 == []
    for e in g2.get_edges_for_pool(P_CURVE):
        assert e.state_status == "UNCERTAIN"
        assert e.state_block == 0
        assert e.state_block_hash == ""
        assert e.state_source == "refresh_error:ValueError"


def test_16_hashless_context_keeps_height_pinned_identifier():
    """A context without a block hash cannot claim hash verification: the
    refresh keeps the legacy height-pinned int identifier (discovery-event
    path), values are refreshed and stamped at the number — but NO hash
    provenance is stamped, and the detector's gate still excludes the
    comparison."""
    g = _graph(_pool(P_V2, "uniswap_v2", rate_usd=2000.0, state_block=BLOCK - 1,
                     state_status="FRESH", state_block_hash=OLD_HASH),
               _pool(P_V3, "uniswap_v3", rate_usd=2050.0, version=3,
                     state_block=BLOCK - 1, state_status="FRESH",
                     state_block_hash=OLD_HASH))
    sync = ProtocolStateSynchronizer(MagicMock(), g, None)
    rec = _Recorder(done={P_V2, P_V3})
    with patch("block_information.multicall3_bulk_refresh", rec.multicall):
        refreshed = sync.refresh_by_addresses({P_V2, P_V3}, _ctx(block_hash=""))
    assert rec.pins == [BLOCK], "legacy height-pinned identifier without a hash"
    assert refreshed == {P_V2, P_V3}
    for e in g.get_edges_for_pool(P_V2):
        assert e.state_status == "FRESH"
        assert e.state_block == BLOCK
        assert e.state_block_hash == "", "no hash may be claimed without one"
    # the detector gate keeps excluding hash-less comparisons entirely
    rec2 = _Recorder(done={P_V2, P_V3})
    with patch("block_information.multicall3_bulk_refresh", rec2.multicall):
        assert _detector(g).on_block(BLOCK, block_context=_ctx(block_hash="")) == []
