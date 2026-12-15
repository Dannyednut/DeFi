"""Canonical block information and protocol state synchronization.

Phase 19: separates event detection from protocol-specific state extraction.
The block processor should identify *what changed*; adapters remain the authority
for *how to read the resulting state*.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List

from utils.multicall3 import multicall3_bulk_refresh

from log import get_logger

log = get_logger("block_information")


def _topic(w3, signature: str) -> str:
    return w3.keccak(text=signature).hex().lower()


@dataclass(frozen=True)
class ProtocolEventSpec:
    protocol: str
    event: str
    topic: str


@dataclass(frozen=True)
class PoolStateChange:
    chain_id: int
    block_number: int
    block_hash: str
    pool_address: str
    protocol: str
    event: str
    transaction_hash: str = ""
    log_index: int = -1
    removed: bool = False
    is_trade: bool = False


@dataclass
class BlockContext:
    chain_id: int
    number: int
    block_hash: str
    parent_hash: str
    timestamp: int
    base_fee: int | None = None
    gas_limit: int = 0
    gas_used: int = 0
    coinbase: str = ""
    state_changes: list[PoolStateChange] = field(default_factory=list)
    discovery_events: list[dict[str, Any]] = field(default_factory=list)
    raw_log_count: int = 0
    ignored_log_count: int = 0

    @property
    def touched_pools(self) -> set[str]:
        return {x.pool_address for x in self.state_changes if not x.removed}


class ProtocolEventRegistry:
    """Protocol-aware event signatures used to identify changed pools.

    Logs are subsequently gated against the known-pool registry, so generic
    signatures such as Sync/Swap do not cause unrelated contracts to refresh.
    """

    SIGNATURES = (
        ("uniswap_v2", "Sync", "Sync(uint112,uint112)"),
        ("uniswap_v3", "Swap", "Swap(address,address,int256,int256,uint160,uint128,int24)"),
        ("uniswap_v3", "Mint", "Mint(address,address,int24,int24,uint128,uint256,uint256)"),
        ("uniswap_v3", "Burn", "Burn(address,int24,int24,uint128,uint256,uint256)"),
        ("curve", "TokenExchange", "TokenExchange(address,int128,uint256,int128,uint256)"),
        ("curve", "TokenExchangeUnderlying", "TokenExchangeUnderlying(address,int128,uint256,int128,uint256)"),
        ("balancer_v2", "Swap", "Swap(bytes32,address,address,uint256,uint256)"),
        ("syncswap", "Swap", "Swap(address,uint256,uint256,uint256,uint256)"),
        ("aerodrome_v2", "Swap", "Swap(address,uint256,uint256,uint256,uint256)"),
        ("aerodrome_v2", "Sync", "Sync(uint112,uint112)"),
        ("aerodrome_v2", "Mint", "Mint(address,uint256,uint256)"),
        ("aerodrome_v2", "Burn", "Burn(address,uint256,uint256)"),
    )

    def __init__(self, w3):
        self.w3 = w3
        self.by_topic: dict[str, list[ProtocolEventSpec]] = {}
        for protocol, event, signature in self.SIGNATURES:
            spec = ProtocolEventSpec(protocol, event, _topic(w3, signature))
            self.by_topic.setdefault(spec.topic, []).append(spec)

    @property
    def topics(self) -> list[str]:
        return list(self.by_topic)

    @staticmethod
    def _topic_key(topic0: Any) -> str:
        """Normalize HexBytes/bytes/string topics to one canonical lookup key."""
        if topic0 is None:
            return ""
        if hasattr(topic0, "hex"):
            return topic0.hex().lower()
        return str(topic0).lower()

    def classify(self, topic0: Any) -> list[ProtocolEventSpec]:
        return self.by_topic.get(self._topic_key(topic0), [])


class BlockInformationCollector:
    """Build a canonical BlockContext and identify protocol state changes."""

    def __init__(self, w3, chain_id: int, graph):
        self.w3 = w3
        self.chain_id = chain_id
        self.graph = graph
        self.events = ProtocolEventRegistry(w3)

    @staticmethod
    def _hex(value: Any) -> str:
        if value is None:
            return ""
        return value.hex() if hasattr(value, "hex") else str(value)

    def collect(self, block_number: int) -> BlockContext:
        header = self.w3.eth.get_block(block_number)
        block_hash = self._hex(getattr(header, "hash", header.get("hash")))
        parent_hash = self._hex(getattr(header, "parentHash", header.get("parentHash")))
        ctx = BlockContext(
            chain_id=self.chain_id,
            number=block_number,
            block_hash=block_hash,
            parent_hash=parent_hash,
            timestamp=int(getattr(header, "timestamp", header.get("timestamp", 0))),
            base_fee=getattr(header, "baseFeePerGas", header.get("baseFeePerGas")),
            gas_limit=int(getattr(header, "gasLimit", header.get("gasLimit", 0))),
            gas_used=int(getattr(header, "gasUsed", header.get("gasUsed", 0))),
            coinbase=self._hex(getattr(header, "miner", header.get("miner", ""))).lower(),
        )
        logs = self.w3.eth.get_logs({
            "fromBlock": block_number,
            "toBlock": block_number,
            "topics": [self.events.topics],
        })
        ctx.raw_log_count = len(logs)
        known = {a.lower(): edges for a, edges in self.graph._pool_index.items()}
        for entry in logs:
            address = str(entry["address"]).lower()
            specs = self.events.classify(entry["topics"][0]) if entry.get("topics") else []
            if not specs:
                ctx.ignored_log_count += 1
                continue
            if address not in known:
                # A recognized protocol event from an unknown contract is a
                # high-confidence discovery signal.  Do not perform RPC work
                # on the block thread; the crawler consumes these hints in the
                # background.
                for spec in specs:
                    ctx.discovery_events.append({
                        "pool_address": address,
                        "protocol": spec.protocol,
                        "event": spec.event,
                        "transaction_hash": self._hex(entry.get("transactionHash")),
                        "block_number": block_number,
                        "block_hash": block_hash,
                        "topics": [self._hex(x) for x in entry.get("topics", [])],
                        "data": self._hex(entry.get("data")),
                    })
                ctx.ignored_log_count += 1
                continue
            tx = self._hex(entry.get("transactionHash"))
            li = int(entry.get("logIndex", -1))
            removed = bool(entry.get("removed", False))
            for spec in specs:
                # A known address can theoretically be represented by multiple
                # protocol labels; retain the graph's canonical protocol.
                graph_protocols = {getattr(e, "protocol", "") for e in known[address]}
                if spec.protocol not in graph_protocols:
                    ctx.ignored_log_count += 1
                    continue
                ctx.state_changes.append(PoolStateChange(
                    self.chain_id, block_number, block_hash, address,
                    spec.protocol, spec.event, tx, li, removed,
                    is_trade=spec.event in {"Swap", "TokenExchange", "TokenExchangeUnderlying"},
                ))
                break
        return ctx


    def collect_range(self, start_block: int, end_block: int, *, chunk_size: int = 100) -> list[BlockContext]:
        """Collect canonical state-change information over a range.

        Catch-up uses the same event registry/gating semantics as live blocks,
        but batches log transport. Headers are only required for the tip in the
        catch-up path because historical state is synchronized once at the tip.

        NOTE: catch-up intentionally does NOT perform new-pool discovery.
        Discovery is a live-block/crawler responsibility (see collect() and
        crawler.py) — during catch-up we only care about refreshing pools we
        already know about, so logs from unknown addresses are simply
        ignored here rather than being queued (a previous version of this
        method built a discovery_events dict for them, but nothing ever
        consumed it during catch-up — _perform_fast_catchup in main.py only
        reads ctx.touched_pools — so it was dead bookkeeping, not a real
        capability).
        """
        if end_block < start_block:
            return []
        known = {a.lower(): edges for a, edges in self.graph._pool_index.items()}
        grouped: dict[int, list[PoolStateChange]] = {}
        for chunk_start in range(start_block, end_block + 1, chunk_size):
            chunk_end = min(end_block, chunk_start + chunk_size - 1)
            logs = self.w3.eth.get_logs({
                "fromBlock": chunk_start,
                "toBlock": chunk_end,
                "topics": [self.events.topics],
            })
            for entry in logs:
                address = str(entry["address"]).lower()
                specs = self.events.classify(entry["topics"][0]) if entry.get("topics") else []
                if not specs or address not in known:
                    continue
                graph_protocols = {getattr(e, "protocol", "") for e in known[address]}
                spec = next((x for x in specs if x.protocol in graph_protocols), None)
                if spec is None:
                    continue
                bn = int(entry.get("blockNumber", 0))
                bh = self._hex(entry.get("blockHash"))
                grouped.setdefault(bn, []).append(PoolStateChange(
                    self.chain_id, bn, bh, address, spec.protocol, spec.event,
                    self._hex(entry.get("transactionHash")), int(entry.get("logIndex", -1)),
                    bool(entry.get("removed", False)),
                    is_trade=spec.event in {"Swap", "TokenExchange", "TokenExchangeUnderlying"},
                ))
        contexts = []
        for bn in sorted(grouped):
            changes = grouped[bn]
            # The block hash comes from the canonical log itself. We deliberately
            # avoid N historical header RPCs during catch-up.
            contexts.append(BlockContext(self.chain_id, bn, changes[0].block_hash, "", 0, state_changes=changes, raw_log_count=len(changes)))
        log.info("[CATCHUP] range=%s-%s tracked_events=%d touched_pools=%d blocks_with_events=%d",
                 start_block, end_block, sum(len(c.state_changes) for c in contexts),
                 len({p for c in contexts for p in c.touched_pools}), len(contexts))
        return contexts


def _block_pinned_identifier(ctx: "BlockContext | None") -> int | dict | None:
    """DSS-WO-ENG-020-R4: eth_call block identifier for a state refresh.

    With a context block hash this returns the EIP-1898 exact-hash identifier
    ``{"blockHash": <hash>, "requireCanonical": True}``. The read is issued
    at the w3.eth.call boundary (utils.multicall3._aggregate3_call,
    DSS-WO-ENG-020-R5), where web3.py passes such a dict verbatim as the
    second eth_call RPC parameter, so the read is served from — or rejected
    against — exactly the context block: a reorged sibling at the same
    height, a pruned header, or a provider that cannot serve hash-addressed
    calls FAILS the read, and the existing exception paths mark the pool
    UNCERTAIN (fail closed). Only then may ``_stamp`` claim the context hash
    as the provenance of the state actually read. (web3 6.20.4's
    ContractFunction.call sugar cannot transmit this identifier — it rejects
    EIP-1898 dicts outright and silently resolves hash strings to numbers.)
    Without a hash the legacy height-pinned int identifier is
    kept (number-only — no hash may be stamped); ``None`` means latest-state
    (no context at all — callers must never stamp FRESH for it).
    """
    if ctx is None:
        return None
    read_hash = (ctx.block_hash or "").lower()
    if read_hash:
        return {"blockHash": read_hash, "requireCanonical": True}
    return int(ctx.number)


class ProtocolStateSynchronizer:
    """Refresh touched pools using protocol-specific state readers."""

    def __init__(self, w3, graph, cache=None):
        self.w3 = w3
        self.graph = graph
        self.cache = cache

    def refresh(self, ctx: BlockContext) -> set[str]:
        """Refresh touched pools, batching ALL protocols through Multicall3.

        Native V2/V3 pools use the fast getReserves()/slot0()/liquidity()
        path. Other protocols (Curve, Balancer, SyncSwap, Aerodrome, ...) are
        batched separately through their adapter's build_refresh_calls()/
        decode_refresh_result() (see registry.refresh_pools_batched and
        protocols/base.py) — previously these were refreshed one pool at a
        time via individual RPC round-trips.

        DSS-WO-MI-105 §2: every eth_call in the refresh batch is PINNED to the
        triggering block (``ctx.number``), so ``state_block``/``state_block_hash``
        stamped on refreshed edges identify the state actually read — not
        merely the event that triggered the read. A read that cannot be served
        at that block fails and the pool is stamped UNCERTAIN (never FRESH).
        DSS-WO-ENG-020-R4: when the context carries the block hash the batch
        is pinned to the EXACT hash via EIP-1898 (``{"blockHash", ...
        "requireCanonical": True}``) instead of the height, so a reorged
        sibling at the same height or a pruned header fails closed rather
        than being stamped with the original context hash.
        """
        refreshed: set[str] = set()
        v2v3: set[str] = set()
        other: set[str] = set()
        for address in ctx.touched_pools:
            protocol = self._protocol(address)
            if protocol in {"uniswap_v2", "uniswap_v3"}:
                v2v3.add(address)
            else:
                other.add(address)

        read_number = int(ctx.number)
        read_hash = ctx.block_hash or ""
        # DSS-WO-ENG-020-R4: hash-pinned EIP-1898 reads when the context
        # carries the block hash — see _block_pinned_identifier.
        read_pin = _block_pinned_identifier(ctx)
        multicall_exc: Exception | None = None
        done: set[str] = set()
        if v2v3:
            try:
                done = self._refresh_multicall3(v2v3, block_identifier=read_pin) or set()
                refreshed.update(done)
            except Exception as exc:
                multicall_exc = exc
                log.warning("Multicall3 state refresh failed for %d pools: %s", len(v2v3), exc)
            # DSS-WO-MI-105-R2 WS-A: a successful aggregate batch does NOT imply
            # every requested pool refreshed — per-call allowFailure failures,
            # incomplete V3 reads, decode/encode failures and whole-chunk
            # failures all leave a pool out of ``done``. Every requested-but-
            # not-refreshed pool becomes UNCERTAIN in graph AND cache
            # (persisted, read provenance cleared) — never left standing at a
            # prior FRESH/STALE status.
            reason = (f"multicall_error:{type(multicall_exc).__name__}" if multicall_exc
                      else "multicall_incomplete")
            for address in v2v3 - done:
                self._mark_uncertain(address, reason)

        if other:
            try:
                from registry import refresh_pools_batched
                pinned, unpinned = refresh_pools_batched(self.w3, self.graph, self.cache, other,
                                                         block_identifier=read_pin)
                refreshed.update(pinned)
                for address in other - pinned - unpinned:
                    self._mark_uncertain(address, "adapter_refresh_incomplete")
                # MI-105-R1 WS-A: fallback reads are LATEST-state reads. Keep the
                # refreshed values, but never attach the context block/hash or a
                # FRESH label to provenance that is not pinned to that block.
                # MI-105-R2 WS-A: the UNCERTAIN transition is persisted to the
                # cache with its read provenance CLEARED, so a reload+warm
                # cannot resurrect the old FRESH status.
                for address in unpinned:
                    self._mark_uncertain(address, "adapter_fallback_unpinned")
            except Exception as exc:
                log.warning("Batched adapter refresh failed for %d pools: %s", len(other), exc)
                for address in other:
                    self._mark_uncertain(address, f"refresh_error:{type(exc).__name__}")

        # Stamp only pools whose read was PINNED to read_number. Because the
        # batch reads are pinned, the stamped state block/hash identify the
        # state actually read (MI-105 §2); a successful refresh now also
        # produces the explicit, truthful FRESH status.
        for address in refreshed:
            protocol = self._protocol(address)
            self._stamp(address, read_number, read_hash, protocol)
        return refreshed

    def refresh_by_addresses(self, addresses: set[str], ctx: BlockContext | None = None) -> set[str]:
        """Refresh a set of known pools, regardless of whether they were touched.

        This is used for explicit discovery events, where the pool is known but
        the event was not emitted in the current block.

        DSS-WO-ENG-020-R4: with a context that carries the block hash, reads
        are pinned to the exact hash via EIP-1898 (fail closed on a reorged
        sibling or a provider that cannot serve hash-addressed calls); a
        hash-less context keeps the legacy height-pinned int read and never
        stamps a hash.
        """
        refreshed: set[str] = set()
        v2v3: set[str] = set()
        other: set[str] = set()
        for address in addresses:
            protocol = self._protocol(address)
            if protocol in {"uniswap_v2", "uniswap_v3"}:
                v2v3.add(address)
            else:
                other.add(address)
        log.info("refresh_by_addresses: v2v3=%d other=%d", len(v2v3), len(other))
        read_number = int(ctx.number) if ctx is not None else None
        read_hash = (ctx.block_hash or "") if ctx is not None else ""
        # DSS-WO-ENG-020-R4: hash-pinned EIP-1898 reads when the context
        # carries the block hash — see _block_pinned_identifier.
        read_pin = _block_pinned_identifier(ctx)
        multicall_exc: Exception | None = None
        done: set[str] = set()
        if v2v3:
            try:
                done = self._refresh_multicall3(v2v3, block_identifier=read_pin) or set()
                refreshed.update(done)
                if read_number is None:
                    # MI-105-R1 WS-A: an unpinned latest-state read must not
                    # leave a prior FRESH label standing over new values.
                    # MI-105-R2 WS-A: persisted to the cache, provenance cleared.
                    for address in done:
                        self._mark_uncertain(address, "multicall_unpinned_latest")
            except Exception as exc:
                multicall_exc = exc
                log.warning("Multicall3 state refresh failed for %d pools: %s", len(v2v3), exc)
            # DSS-WO-MI-105-R2 WS-A: same requested-vs-refreshed semantics as
            # refresh() — partial failures and unpinned reads both end UNCERTAIN
            # in graph AND cache, on both synchronizer paths (ctx present or not).
            reason = (f"multicall_error:{type(multicall_exc).__name__}" if multicall_exc
                      else "multicall_incomplete")
            for address in v2v3 - done:
                self._mark_uncertain(address, reason)

        if other:
            try:
                from registry import refresh_pools_batched
                pinned, unpinned = refresh_pools_batched(self.w3, self.graph, self.cache, other,
                                                         block_identifier=read_pin)
                refreshed.update(pinned)
                for address in other - pinned - unpinned:
                    self._mark_uncertain(address, "adapter_refresh_incomplete")
                # MI-105-R1 WS-A: fallback reads are LATEST-state reads — keep the
                # values, never stamp FRESH provenance for them.
                # MI-105-R2 WS-A: persisted to the cache, provenance cleared.
                for address in unpinned:
                    self._mark_uncertain(address, "adapter_fallback_unpinned")
            except Exception as exc:
                log.warning("Batched adapter refresh failed for %d pools: %s", len(other), exc)
                for address in other:
                    self._mark_uncertain(address, f"refresh_error:{type(exc).__name__}")

        # Stamp FRESH only pools whose read was PINNED to the context block —
        # and only when an explicit block context was supplied (MI-105 §2:
        # no provenance claim without a pinned read block; MI-105-R1 WS-A:
        # unpinned fallback pools are refreshed but marked UNCERTAIN above).
        if ctx is not None:
            for address in refreshed:
                self._stamp(address, read_number, read_hash, self._protocol(address))
        return refreshed

    def _mark_uncertain(self, address: str, source: str) -> None:
        """DSS-WO-MI-105-R2 WS-A: mark a pool UNCERTAIN in the live graph AND
        persist the transition through the existing PoolCache.

        The current-read block/hash fields are CLEARED (an unpinned or failed
        read has no block it can claim), so the previous verified provenance
        never survives as if it described newly refreshed values, and a cache
        reload + warm_graph cannot resurrect the old FRESH status."""
        self.graph.mark_pool_state(
            address,
            status="UNCERTAIN",
            source=source,
            clear_read_provenance=True,
            cache=getattr(self, "cache", None),
        )

    def _version(self, address: str) -> int:
        edges = self.graph._pool_index.get(address.lower(), [])
        return int(edges[0].version) if edges else 0

    def _protocol(self, address: str) -> str:
        edges = self.graph._pool_index.get(address.lower(), [])
        return edges[0].protocol if edges else ""

    def _refresh_multicall3(self, addresses: set[str], *,
                            block_identifier: int | dict | None = None) -> set[str]:
        """Refresh V2/V3 pools using Multicall3.

        Multicall3 is the canonical batch reader for V2/V3 pools.  It is not
        used for other protocols because their state shape is not reducible to
        the V2/V3 reserve ABI.

        DSS-WO-ENG-020-R4: ``block_identifier`` may be a height int, an
        EIP-1898 exact-hash dict ``{"blockHash": ..., "requireCanonical":
        True}`` (passed verbatim by web3.py to eth_call), or ``None``
        (latest-state — callers that stamp provenance MUST pass an explicit
        block).
        """
        return multicall3_bulk_refresh(self.w3, self.graph, self.cache, addresses,
                                       block_identifier=block_identifier) or set()
    
    def _refresh_one(self, address: str, ctx: BlockContext) -> None:
        address = address.lower()
        protocol = self._protocol(address)
        log.info("refresh_one: pool=%s protocol=%s block=%d", address, protocol, ctx.number)
        # Registry owns the existing V2/V3/Curve/Aerodrome/SyncSwap state
        # construction. Import lazily so this information layer remains usable
        # in source-level/unit tests without importing the Web3-heavy graph.
        from registry import update_pool_reserves
        update_pool_reserves(self.w3, self.graph, address, self.cache)

    def _stamp(self, address: str, read_number: int | None, read_hash: str, protocol: str) -> None:
        """Stamp refreshed edges with the provenance of the state ACTUALLY read.

        DSS-WO-MI-105 §2: the caller pinned every batch eth_call to
        ``read_number``, so this stamp identifies the read state — and a
        successful refresh now produces the explicit, truthful FRESH status
        (previously the prior status, e.g. STALE from a cache load, survived a
        successful refresh and contradicted the new block/hash stamp). The
        same state fields are persisted into the pool cache so a reload keeps
        the truthful provenance instead of falling back to a default.
        """
        if read_number is None:
            return
        edges = self.graph._pool_index.get(address.lower(), [])
        if not edges:
            return
        # Stamp every direction after the protocol-specific refresh. Re-add via
        # the graph's canonical mutation path so adjacency indexes remain equal.
        from dataclasses import replace
        stamped = []
        for e in edges:
            stamped.append(replace(
                e,
                state_block=int(read_number),
                state_block_hash=read_hash or "",
                state_source=f"onchain:{protocol}:block_log",
                state_status="FRESH",
            ))
        if stamped:
            self.graph.upsert_pool_edges(stamped)
        cache = getattr(self, "cache", None)
        if cache is not None:
            try:
                cache.update_pool_state(
                    address,
                    state_block=int(read_number),
                    state_block_hash=read_hash or "",
                    state_source=f"onchain:{protocol}:block_log",
                    state_status="FRESH",
                )
            except Exception as exc:
                log.debug("cache state stamp skipped for %s: %s", address, exc)
