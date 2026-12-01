"""
Enhanced Crawler Module
==================
Background pool discovery with multi-source support.
"""
from __future__ import annotations

import asyncio
import logging
import time
import queue
from typing import TYPE_CHECKING, Optional
from random import choice

if TYPE_CHECKING:
    from web3 import Web3
    from graph import TokenGraph

from cache import PoolCache
from tvl import estimate_tvl_v2, estimate_tvl_v3, is_above_min_liquidity, init_prices
from config import (
    get_chain, MIN_LIQUIDITY_USD, NATIVE_PRICE_USD, CHAIN_ID,
    UNISWAP_V2_FACTORY_ABI, UNISWAP_V3_FACTORY_ABI,
    UNISWAP_V2_PAIR_ABI, UNISWAP_V3_POOL_ABI,
    CRAWLER_V3_CHUNK, CRAWLER_V2_BATCH, CRAWLER_TICK_SLEEP, STALE_REFRESH_INTERVAL,
    get_subgraph_providers,
)
from graph import PoolEdge
from utils.graph_client import GraphClient
from registry import register_new_pool
from protocols import CurveAdapter, BalancerV2Adapter

from log import get_logger
log = get_logger("crawler")


class EventBatchAccountingError(RuntimeError):
    """Event-discovery batch accounting invariant violation — duplicate
    finalization of one batch, or a task_done() imbalance against the queue.

    DSS-WO-MI-106-R2 WS-B: this is NOT an ordinary processing failure. The
    worker logs it at ERROR level and lets it escape its ordinary recovery
    handler (the worker stops rather than continue as though the batch had
    been accounted for), and finalization is never retried after a partial
    execution."""


class PoolCrawler:
    """
    Background pool crawler with V2/V3 workers.
    """
    
    def __init__(self, w3: "Web3", graph: "TokenGraph", cache: PoolCache, price_oracle: Optional["PriceOracle"] = None):
        self._w3 = w3
        self._graph = graph
        self._cache = cache
        self._price_oracle = price_oracle
        self._chain = get_chain()
        
        init_prices(NATIVE_PRICE_USD, self._chain.wrapped_native, self._chain.stablecoins)
        
        # Stats
        self.v2_discovered = 0
        self.v2_filtered = 0
        self.v3_discovered = 0
        self.v3_filtered = 0
        self.stale_refreshed = 0
        self._v3_target: dict = {}
        self.running = False
        self._graph_client = GraphClient()
        self._subgraph_providers = get_subgraph_providers(CHAIN_ID)
        self._event_discovery_queue: queue.Queue[dict] = queue.Queue(maxsize=1000)
        # DSS-WO-MI-106 WS-B: in-flight deduplication state. A key is added
        # when a hint is QUEUED and released on EVERY terminal outcome
        # (registered / already registered / no candidate / verification
        # failure / batch crash / cancellation). It never accumulates the
        # lifetime history of every address ever observed: a failed discovery
        # must not poison the set against a later retry.
        self._event_discovery_seen: set[tuple[str, str]] = set()
        self._event_discovery_enqueued_at: dict[tuple[str, str], float] = {}
        self._event_discovery_high_water = 0
        self.event_discovery_enqueued = 0
        self.event_discovery_processed = 0
        self.event_discovery_dropped = 0
        self.event_discovery_invalid = 0
        self.event_discovery_coalesced = 0
        self.event_discovery_already_registered = 0
        self.event_discovery_batches = 0
        self.event_discovery_batch_hints = 0
        self.event_discovery_generic_hints = 0
        self.event_discovery_specialized_hints = 0
        self.event_discovery_fallback_hints = 0
        self.event_discovery_registrations = 0
        self.event_discovery_verification_failures = 0
        self.event_discovery_released_registered = 0
        self.event_discovery_released_retry = 0
        self.event_discovery_batch_errors = 0
        self.event_discovery_batch_seconds = 0.0
        self.event_discovery_last_batch = {}
    
    async def start(self) -> list[asyncio.Task]:
        """Launch all crawler workers."""
        self.running = True
        tasks = []
        
        # Primary: Bulk bootstrap from subgraph if available
        # await self._bootstrap_from_subgraph()
        
        # Secondary: Incremental discovery workers (only for new pools post-bootstrap)
        # V2 Workers: Index + Logs
        for dex in self._chain.dexes:
            if not dex.enabled:
                continue
            if dex.protocol == "curve":
                tasks.append(asyncio.create_task(
                    self._curve_bootstrap(dex), name=f"crawler_curve_{dex.name}"
                ))
                continue
            if dex.protocol == "balancer_v2":
                tasks.append(asyncio.create_task(
                    self._balancer_bootstrap(dex), name=f"crawler_balancer_{dex.name}"
                ))
                continue
            if dex.protocol == "syncswap":
                tasks.append(asyncio.create_task(self._syncswap_log_worker(dex), name=f"crawler_syncswap_{dex.name}"))
                continue
            if dex.protocol == "aerodrome_v2":
                # Aerodrome's factory is keyed by (tokenA, tokenB, stable), so
                # vanilla allPairs/PairCreated workers are not valid here.
                tasks.append(asyncio.create_task(
                    self._aerodrome_log_worker(dex), name=f"crawler_aerodrome_{dex.name}"
                ))
                continue
            if dex.name.lower() in self._subgraph_providers:
                tasks.append(asyncio.create_task(
                    self._bootstrap_from_subgraph(dex),
                    name=f"crawler_bootstrap_{dex.name}",
                ))
            elif dex.version == 2 and dex.factory:
                # V2 discovery is THIS log-based worker only: the old
                # _v2_worker index scanner (allPairsLength()/allPairs(i),
                # one RPC call per new pair) was retired by
                # DSS-WO-ENG-017 §4B as a strictly more expensive duplicate
                # of the same discovery responsibility that nothing could
                # activate. One get_logs call here finds many new pairs at
                # once, and the event-discovery worker below catches
                # PairCreated events for factories outside this loop.
                tasks.append(asyncio.create_task(
                    self._v2_log_worker(dex.factory, dex.name, dex.fee_bps, dex.deploy_block),
                    name=f"crawler_v2_logs_{dex.name}",
                ))
            elif dex.version == 3 and dex.factory:
                tasks.append(asyncio.create_task(
                    self._v3_worker(dex.factory, dex.name, dex.deploy_block),
                    name=f"crawler_v3_{dex.name}",
                ))
        
        tasks.append(asyncio.create_task(self._event_discovery_worker(), name="crawler_event_discovery"))
        tasks.append(asyncio.create_task(self._stale_refresher(), name="crawler_stale"))
        tasks.append(asyncio.create_task(self._authoritative_tvl_loop(), name="crawler_gecko_tvl"))
        tasks.append(asyncio.create_task(self._garbage_collector(), name="crawler_gc"))
        
        # Token-metadata backfill (DSS-WO-ENG-017 §4B — deliberate
        # disposition: retained, NOT started). _metadata_backfill_loop()
        # (below) is the only component that re-fetches symbol/decimals/
        # price metadata for graph tokens discovered WITHOUT it (its
        # absence breaks USD pricing for those tokens). It is a slow,
        # subgraph-bound maintenance job, deliberately not started in the
        # default worker set. To activate it manually, uncomment the task
        # line below (or call crawler._metadata_backfill_loop() from an
        # operator console); it exits cleanly with the crawler's stop flag.
        #
        # tasks.append(asyncio.create_task(self._metadata_backfill_loop(), name="crawler_metadata_backfill"))
        
        log.info(f"{len(tasks)} workers started")
        return tasks

    def enqueue_event_discovery(self, hints: list[dict]) -> int:
        """Queue unknown-pool event hints for non-blocking discovery.

        The block processor only records the event; all RPC/API work happens
        on the crawler event loop. Duplicate (protocol, pool) hints are
        coalesced while pending, and already-registered pools are skipped
        (graph.has_pool is the durable protection). Every disposition is
        counted: accepted, coalesced, already-registered, invalid, dropped.

        DSS-WO-MI-106 WS-B: the queue stays bounded; the queue-full path
        remains explicit and measurable."""
        added = 0
        for hint in hints or []:
            address = str(hint.get("pool_address", "")).lower()
            protocol = str(hint.get("protocol", "")).lower()
            if not address.startswith("0x") or not protocol:
                self.event_discovery_invalid += 1
                continue
            key = (protocol, address)
            if key in self._event_discovery_seen:
                # duplicate hint coalesced while the earlier one is still
                # queued/in-flight — NOT a permanent "seen forever" mark
                self.event_discovery_coalesced += 1
                continue
            if self._graph.has_pool(address):
                self.event_discovery_already_registered += 1
                continue
            try:
                hint = dict(hint)
                hint["_enqueued_at"] = time.time()
                self._event_discovery_queue.put_nowait(hint)
                self._event_discovery_seen.add(key)
                self._event_discovery_enqueued_at[key] = hint["_enqueued_at"]
                self.event_discovery_enqueued += 1
                added += 1
                depth = self._event_discovery_queue.qsize()
                if depth > self._event_discovery_high_water:
                    self._event_discovery_high_water = depth
            except queue.Full:
                self.event_discovery_dropped += 1
                log.warning("Event discovery queue full; dropping pool=%s protocol=%s (dropped=%d)",
                            address[:10], protocol, self.event_discovery_dropped)
        return added

    @property
    def event_discovery_oldest_pending_age(self) -> float:
        """Age (seconds) of the oldest hint currently queued/in-flight."""
        stamps = self._event_discovery_enqueued_at.values()
        if not stamps:
            return 0.0
        return max(0.0, time.time() - min(stamps))

    def _release_event_key(self, key: tuple[str, str], *, registered: bool) -> None:
        """Release ONE in-flight dedup key (DSS-WO-MI-106 WS-B).

        `registered=True` — the pool is in the graph; graph.has_pool() is the
        durable protection against re-registration. `registered=False` — the
        attempt failed or found nothing; the key is dropped so a LATER event
        can retry the discovery (no permanent poisoning)."""
        self._event_discovery_seen.discard(key)
        self._event_discovery_enqueued_at.pop(key, None)
        if registered:
            self.event_discovery_released_registered += 1
        else:
            self.event_discovery_released_retry += 1

    def event_discovery_stats(self) -> dict:
        """Aggregate queue/worker accounting (DSS-WO-MI-106 §3B metrics)."""
        return {
            "enqueued": self.event_discovery_enqueued,
            "processed_registered": self.event_discovery_processed,
            "dropped_queue_full": self.event_discovery_dropped,
            "invalid": self.event_discovery_invalid,
            "coalesced_duplicates": self.event_discovery_coalesced,
            "already_registered": self.event_discovery_already_registered,
            "queued_now": self._event_discovery_queue.qsize(),
            "queue_high_water": self._event_discovery_high_water,
            "in_flight_keys": len(self._event_discovery_seen),
            "oldest_pending_age_s": round(self.event_discovery_oldest_pending_age, 2),
            "batches": self.event_discovery_batches,
            "batch_hints": self.event_discovery_batch_hints,
            "generic_hints": self.event_discovery_generic_hints,
            "specialized_hints": self.event_discovery_specialized_hints,
            "fallback_hints": self.event_discovery_fallback_hints,
            "registrations": self.event_discovery_registrations,
            "verification_failures": self.event_discovery_verification_failures,
            "released_registered": self.event_discovery_released_registered,
            "released_for_retry": self.event_discovery_released_retry,
            "batch_errors": self.event_discovery_batch_errors,
            "batch_seconds_total": round(self.event_discovery_batch_seconds, 3),
            "last_batch": dict(self.event_discovery_last_batch),
        }

    async def _event_discovery_worker(self) -> None:
        """Low-priority discovery consumer with batched on-chain verification.

        MI-106-R1 WS-B: finalization is EXACTLY ONCE per drained batch. The
        worker creates a per-batch finalization state and passes it into
        `_process_event_batch`, whose finally-block is the SOLE owner of
        `_finish_event_batch` for batches that reached processing. The worker
        only finalizes here when the batch never reached the processor
        (interrupted during the drain loop). `_finish_event_batch` refuses a
        second finalization — a duplicate-finalization invariant violation is
        never suppressed.

        MI-106-R2 WS-B: an accounting invariant failure
        (EventBatchAccountingError — duplicate finalization or task_done()
        imbalance) is logged at ERROR level and ESCAPES the worker's ordinary
        recovery handler: the worker stops instead of continuing as though the
        batch was successfully accounted for. Ordinary candidate, verification
        and registration failures keep their existing debug-and-continue
        recovery, and finalization is never retried after a partial
        execution."""
        while self.running:
            batch = []
            state = {"finalized": False}
            try:
                try:
                    batch.append(self._event_discovery_queue.get_nowait())
                except queue.Empty:
                    await asyncio.sleep(0.10)
                    continue

                # Drain a bounded batch so a burst of block events becomes a
                # small number of Multicall3 eth_call requests rather than one
                # RPC sequence per pool.
                deadline = time.monotonic() + 0.025
                while len(batch) < 50 and time.monotonic() < deadline:
                    try:
                        batch.append(self._event_discovery_queue.get_nowait())
                    except queue.Empty:
                        await asyncio.sleep(0)
                        break

                await self._process_event_batch(batch, state=state)
            except asyncio.CancelledError:
                # DSS-WO-MI-106 WS-B: cancellation releases every claimed
                # in-flight key and completes the queue bookkeeping — a
                # shutdown must not leave items unaccounted for. Exactly-once:
                # if the processor was entered, its finally-block already
                # finalized this batch (state guard); only an interruption
                # BEFORE the processor ran finalizes here.
                if not state.get("finalized"):
                    self._finalize_worker_batch(batch, state, "cancelled")
                return
            except EventBatchAccountingError as exc:
                # MI-106-R2 WS-B: an accounting invariant violation is NOT an
                # ordinary processing failure — log it as an error and let it
                # escape; the worker must not continue as though the batch was
                # successfully accounted for. No retry of finalization.
                log.error(
                    "Event-discovery accounting invariant violated — worker "
                    "stopping (batch_size=%d): %s", len(batch), exc,
                )
                raise
            except Exception as exc:
                log.debug("Event discovery batch crashed: %s", exc)
                self.event_discovery_batch_errors += 1
                if not state.get("finalized"):
                    # crash during the drain loop (before the processor ran):
                    # the worker owns finalization for that case; an invariant
                    # failure raised HERE is still fail-loud — it escapes this
                    # ordinary recovery handler via _finalize_worker_batch.
                    self._finalize_worker_batch(batch, state, "crashed")

    def _finalize_worker_batch(self, batch: list[dict], state: dict, reason: str) -> None:
        """Worker-side finalization for batches that never reached the
        processor. MI-106-R2 WS-B: an accounting invariant failure raised by
        the finalizer is logged at ERROR level and re-raised — it must not be
        absorbed by the caller's ordinary recovery path, and finalization is
        never retried after it partially executed."""
        try:
            self._finish_event_batch(batch, state=state, reason=reason)
        except EventBatchAccountingError as exc:
            log.error(
                "Event-discovery accounting invariant violated during worker "
                "finalization (reason=%s, batch_size=%d): %s", reason, len(batch), exc,
            )
            raise

    async def _process_event_batch(self, batch: list[dict], *, state: dict | None = None) -> None:
        """Verify and register ONE drained batch of hints.

        DSS-WO-MI-106 WS-B: every outcome path releases the claimed in-flight
        dedup keys and completes task_done() bookkeeping exactly once per
        item — registration success, already-registered, verification finding
        nothing, verification failures, per-candidate registration exceptions
        (isolated so ONE bad pool no longer discards the whole batch), and
        unexpected crashes. Registrations inside a batch run concurrently
        (bounded by register_new_pool's existing registration semaphore).
        MI-106-R1: this method's finally-block is the SOLE finalizer for
        batches that reach it; `state` carries the exactly-once guard.
        MI-106-R2: the finalization reason records the ACTUAL batch outcome —
        "normal" completion, "cancelled" on cancellation during processing,
        "crashed" on an unexpected processing exception — while remaining
        exactly-once with retryable-key release and one task_done() per item."""
        if state is None:
            state = {"finalized": False}
        started = time.monotonic()
        claimed: list[tuple[str, str]] = []
        seen_keys: set[tuple[str, str]] = set()
        for hint in batch:
            key = (str(hint.get("protocol", "")).lower(), str(hint.get("pool_address", "")).lower())
            claimed.append(key)
            seen_keys.add(key)
        self.event_discovery_batches += 1
        self.event_discovery_batch_hints += len(batch)

        generic = [h for h in batch if str(h.get("protocol", "")).lower() in {"uniswap_v2", "uniswap_v3"}]
        self.event_discovery_generic_hints += len(generic)
        terminal: set[tuple[str, str]] = set()   # keys fully dispositioned
        registered_keys: set[tuple[str, str]] = set()
        outcome = "normal"   # MI-106-R2: actual outcome recorded by the finalizer

        try:
            # ── Generic V2/V3 hints: batch-verify via Multicall3 ────────────
            if generic:
                candidates: list[dict] = []
                try:
                    from utils.multicall3 import multicall3_discover_event_hints
                    candidates = await asyncio.get_running_loop().run_in_executor(
                        None, multicall3_discover_event_hints, self._w3, generic
                    ) or []
                except Exception as exc:
                    # Batch-level failure: count it and leave the keys claimed
                    # — the finally-block releases them so a LATER event can
                    # retry (the old code kept them in the dedup set forever).
                    self.event_discovery_verification_failures += len(generic)
                    log.debug("Batched generic event discovery failed: %s", exc)

                async def _register_generic(c: dict) -> tuple[tuple[str, str], bool]:
                    """Register one verified candidate. Returns (key, ok)."""
                    h = c["hint"]
                    key = (str(h.get("protocol", "")).lower(), str(c["pool_address"]).lower())
                    try:
                        await register_new_pool(
                            self._w3, self._graph, self._cache, self._graph_client,
                            c["pool_address"], c["dex"].name, c["dex"].version,
                            c["fee"] // 100 if c["fee"] is not None and c["dex"].version == 3 else c["dex"].fee_bps,
                            token0=c["token0"], token1=c["token1"],
                            protocol=c["dex"].protocol, metadata={"event_discovered": True},
                            expand_related=False,
                        )
                    except Exception as exc:
                        # Per-candidate isolation: ONE bad registration no
                        # longer discards the remaining candidates of the batch.
                        log.debug("Event-hint registration failed pool=%s: %s", key[1][:10], exc)
                        return key, False
                    if self._graph.has_pool(c["pool_address"]):
                        self.event_discovery_processed += 1
                        self.event_discovery_registrations += 1
                        return key, True
                    return key, False

                # Skip candidates whose pool got registered meanwhile.
                to_register = [
                    c for c in candidates
                    if self._hint_key(c.get("hint")) not in terminal
                    and not self._graph.has_pool(str(c.get("pool_address", "")).lower())
                ]
                for c in candidates:
                    key = self._hint_key(c.get("hint"))
                    if self._graph.has_pool(str(c.get("pool_address", "")).lower()):
                        terminal.add(key)
                        registered_keys.add(key)
                if to_register:
                    results = await asyncio.gather(
                        *(_register_generic(c) for c in to_register), return_exceptions=True
                    )
                    for res in results:
                        if isinstance(res, BaseException):
                            # gather-level safety net (should not happen with
                            # return_exceptions=True + internal isolation)
                            self.event_discovery_verification_failures += 1
                            continue
                        key, ok = res
                        terminal.add(key)
                        if ok:
                            registered_keys.add(key)

                # Hints with NO verified candidate (introspection found
                # nothing / verification negative): release for a later retry.
                for h in generic:
                    key = self._hint_key(h)
                    if key not in terminal and not self._graph.has_pool(key[1]):
                        terminal.add(key)
                        self._release_event_key(key, registered=False)

            # ── Specialized protocols: batch-verify via Multicall3 first ────
            # (Curve/Balancer/SyncSwap/Aerodrome), same idea as the generic
            # v2/v3 path above.
            from protocols import ProtocolRegistry, PoolRef
            from utils.multicall3 import multicall3_batch_discover_specialized
            registry = ProtocolRegistry(self._w3)
            chain = self._chain
            batchable = []       # (ref, adapter, hint, dex)
            unbatchable = []     # hints needing the sequential fallback
            self.event_discovery_specialized_hints += len(batch) - len(generic)
            for hint in batch:
                protocol = str(hint.get("protocol", "")).lower()
                address = str(hint.get("pool_address", "")).lower()
                key = (protocol, address)
                if key in terminal or self._graph.has_pool(address):
                    if self._graph.has_pool(address) and key not in terminal:
                        terminal.add(key)
                        registered_keys.add(key)
                    continue
                if protocol in {"uniswap_v2", "uniswap_v3"}:
                    continue  # handled by the generic stage above
                dex = next((d for d in chain.dexes if d.enabled and d.protocol == protocol), None)
                if dex is None:
                    unbatchable.append(hint)
                    continue
                adapter = registry.get(dex)
                if adapter is None or not adapter.supports_batched_discovery():
                    unbatchable.append(hint)
                    continue
                metadata = {}
                try:
                    if protocol == "curve":
                        topics = hint.get("topics") or []
                        if len(topics) < 4:
                            unbatchable.append(hint)
                            continue
                        metadata = {"i": int(topics[2], 16), "j": int(topics[3], 16)}
                    elif protocol == "balancer_v2":
                        topics = hint.get("topics") or []
                        if len(topics) < 2:
                            unbatchable.append(hint)
                            continue
                        metadata = {"pool_id": topics[1]}
                except Exception:
                    unbatchable.append(hint)
                    continue
                ref = PoolRef(address, protocol, dex.name, None, None, dex.fee_bps, metadata)
                batchable.append((ref, adapter, hint, dex))

            if batchable:
                verified: dict = {}
                try:
                    pairs = [(ref, adapter) for ref, adapter, _, _ in batchable]
                    verified = await asyncio.get_running_loop().run_in_executor(
                        None, multicall3_batch_discover_specialized, self._w3, pairs
                    ) or {}
                except Exception as exc:
                    log.debug("Batched specialized event discovery failed: %s", exc)
                    unbatchable.extend(h for _, _, h, _ in batchable)

                async def _register_specialized(ref, dex, state) -> tuple[tuple[str, str], bool]:
                    key = (ref.protocol, ref.address)
                    try:
                        if ref.protocol == "balancer_v2":
                            # Balancer pools can have >2 tokens — every
                            # direction needs its own register_new_pool()
                            # call, same as discover_from_event()'s
                            # non-batched path.
                            tokens = state.get("tokens") or []
                            for a in tokens:
                                for b in tokens:
                                    if a == b:
                                        continue
                                    await register_new_pool(
                                        self._w3, self._graph, self._cache, self._graph_client,
                                        ref.address, dex.name, 2, 0,
                                        token0=a, token1=b, protocol=ref.protocol,
                                        metadata=state, expand_related=False,
                                    )
                        else:
                            await register_new_pool(
                                self._w3, self._graph, self._cache, self._graph_client,
                                ref.address, dex.name, 2,
                                dex.fee_bps if ref.protocol != "curve" else 0,
                                token0=state.get("token0"), token1=state.get("token1"),
                                protocol=ref.protocol, metadata=state, expand_related=False,
                            )
                    except Exception as exc:
                        log.debug("Specialized registration failed pool=%s: %s", ref.address[:10], exc)
                        return key, False
                    if self._graph.has_pool(ref.address):
                        self.event_discovery_processed += 1
                        self.event_discovery_registrations += 1
                        return key, True
                    return key, False

                reg_jobs = []
                for ref, adapter, hint, dex in batchable:
                    key = (ref.protocol, ref.address)
                    if key in terminal or self._graph.has_pool(ref.address):
                        if self._graph.has_pool(ref.address) and key not in terminal:
                            terminal.add(key)
                            registered_keys.add(key)
                        continue
                    state = verified.get(ref.address)
                    if not state:
                        # Verification returned no state: release the key so a
                        # LATER event can retry (was: poisoned forever).
                        terminal.add(key)
                        self._release_event_key(key, registered=False)
                        continue
                    terminal.add(key)
                    reg_jobs.append((ref, dex, state))
                if reg_jobs:
                    results = await asyncio.gather(
                        *(_register_specialized(ref, dex, state) for ref, dex, state in reg_jobs),
                        return_exceptions=True,
                    )
                    for res in results:
                        if isinstance(res, BaseException):
                            self.event_discovery_verification_failures += 1
                            continue
                        key, ok = res
                        if ok:
                            registered_keys.add(key)

            # ── Sequential fallback: anything with no matching dex/adapter,
            # or that failed batched verification above. ────────────────────
            from registry import discover_from_event
            for hint in unbatchable:
                protocol = str(hint.get("protocol", "")).lower()
                key = (protocol, str(hint.get("pool_address", "")).lower())
                self.event_discovery_fallback_hints += 1
                try:
                    if key in terminal or self._graph.has_pool(key[1]):
                        if self._graph.has_pool(key[1]) and key not in terminal:
                            terminal.add(key)
                            registered_keys.add(key)
                        continue
                    terminal.add(key)
                    ok = await discover_from_event(
                        self._w3, self._graph, self._cache, self._graph_client, hint,
                    )
                    if ok and self._graph.has_pool(key[1]):
                        self.event_discovery_processed += 1
                        self.event_discovery_registrations += 1
                        self._release_event_key(key, registered=True)
                    else:
                        # failed, or succeeded without taking effect in the
                        # graph — either way a later event may retry
                        self._release_event_key(key, registered=False)
                except Exception as exc:
                    log.debug("Event discovery failed pool=%s: %s", key[1][:10], exc)
                    self.event_discovery_verification_failures += 1

        except asyncio.CancelledError:
            # MI-106-R2: record the actual outcome, then let the finally-block
            # finalize exactly once before the cancellation propagates.
            outcome = "cancelled"
            raise
        except Exception:
            # MI-106-R2: unexpected processing exception — the finalizer must
            # record "crashed" rather than the default "normal".
            outcome = "crashed"
            raise
        finally:
            self._finish_event_batch(
                batch, state=state, terminal=terminal, registered_keys=registered_keys,
                seen_keys=seen_keys, started=started, reason=outcome,
            )

    @staticmethod
    def _hint_key(hint: dict | None) -> tuple[str, str]:
        if not hint:
            return ("", "")
        return (str(hint.get("protocol", "")).lower(), str(hint.get("pool_address", "")).lower())

    def _finish_event_batch(
        self,
        batch: list[dict],
        *,
        state: dict | None = None,
        terminal=None,
        registered_keys=None,
        seen_keys=None,
        started: float | None = None,
        reason: str = "normal",
    ) -> None:
        """Single accounting path for EVERY batch outcome (normal, crash,
        cancellation): release any claimed key that did not reach a terminal
        disposition and call task_done() exactly once per dequeued item.

        MI-106-R1 WS-B: `state` makes finalization EXACTLY ONCE — a second
        call for the same batch raises EventBatchAccountingError instead of
        being suppressed, and a double task_done() ValueError is never
        swallowed. MI-106-R2 WS-B: invariant failures raise the explicit
        EventBatchAccountingError (logged as an error and allowed to escape
        the worker's ordinary recovery handler); finalization is never
        retried after it partially executed (the state is marked finalized
        before any side effect that can fail)."""
        if state is None:
            state = {"finalized": False}
        if state.get("finalized"):
            raise EventBatchAccountingError(
                "event-discovery batch finalized twice — accounting invariant violated "
                f"(reason={reason}, size={len(batch)})"
            )
        state["finalized"] = True
        if terminal is None:
            terminal = set()
        if registered_keys is None:
            registered_keys = set()
        claimed = seen_keys if seen_keys is not None else {
            (str(h.get("protocol", "")).lower(), str(h.get("pool_address", "")).lower())
            for h in batch
        }
        for key in claimed:
            if key in self._event_discovery_seen and key not in registered_keys:
                # Never reached a terminal disposition (crash/cancel/partial):
                # release for a later retry instead of poisoning the set.
                self._release_event_key(key, registered=False)
        for key in registered_keys:
            # Registered pools stay out of the in-flight set permanently —
            # graph.has_pool() is the durable protection; releasing keeps the
            # set bounded (the old code kept them forever).
            self._release_event_key(key, registered=True)
        for _ in batch:
            # Exactly-once accounting: a stale ValueError here means the
            # caller double-finalized — surface it as the explicit accounting
            # invariant failure, never suppress it (MI-106-R2 WS-B).
            try:
                self._event_discovery_queue.task_done()
            except ValueError as exc:
                raise EventBatchAccountingError(
                    "task_done() accounting imbalance for event-discovery batch "
                    f"(size={len(batch)}, reason={reason})"
                ) from exc
        duration = time.monotonic() - started if started is not None else 0.0
        # MI-106-R2 WS-B: only a batch that actually held dequeued items
        # records outcome statistics — an empty finalization (e.g. the worker
        # cancelled while idle) has nothing to account for and must not
        # clobber the previous real batch's recorded outcome.
        if batch:
            self.event_discovery_batch_seconds += duration
            self.event_discovery_last_batch = {
                "size": len(batch),
                "seconds": round(duration, 3),
                "registered": len(registered_keys),
                "reason": reason,
                "queue_depth": self._event_discovery_queue.qsize(),
            }
            log.debug(
                "Event discovery batch: size=%d registered=%d released_retry=%d "
                "in_flight=%d depth=%d oldest=%.1fs took=%.3fs",
                len(batch), self.event_discovery_registrations,
                self.event_discovery_released_retry, len(self._event_discovery_seen),
                self._event_discovery_queue.qsize(), self.event_discovery_oldest_pending_age,
                duration,
            )

    async def _bootstrap_from_subgraph(self, dex) -> None:
        """
        Primary pool discovery: Bulk fetch all pools from subgraph.
        Falls back to nothing - workers will handle RPC discovery for chains without subgraph.
        """
        log.info("Bootstrapping pools from subgraphs...")
        
        # for dex in self._chain.dexes:
        dex_key = dex.name.lower()
        if dex_key not in self._subgraph_providers:
            log.info(f"No subgraph for {dex.name}, skipping bootstrap (will use RPC workers)")
            return False
        
        try:
            log.info(f"Fetching all pools from subgraph for {dex.name}...")
            # Fetch all pools with empty list and intersect=False
            existing_pools = [addr for addr, p in self._cache._pools.items() if p["dex"] == dex.name]
            pools = await self._graph_client.get_pools_data(
                dex_name=dex_key,
                pool_addresses=existing_pools,  # empty = fetch all
                intersect=False     # fetch all, not just intersection
            )
            
            if not pools:
                log.warning(f"No pools returned from subgraph for {dex.name}")
                return False
            
            log.info(f"Got {len(pools)} pools from subgraph for {dex.name}, registering...")
            registered = 0
            skipped = 0
            
            for pool_data in pools:
                if not self.running:
                    return
                
                pool_addr = pool_data.get("id", "").lower()
                if not pool_addr:
                    skipped += 1
                    continue
                
                # Skip if already cached
                if self._cache.has_pool(pool_addr):
                    skipped += 1
                    continue
                
                try:
                    await register_new_pool(
                        self._w3, self._graph, self._cache, self._graph_client,
                        pool_addr, dex.name, dex.version, dex.fee_bps
                    )
                    registered += 1
                    if dex.version == 2:
                        self.v2_discovered += 1
                    else:
                        self.v3_discovered += 1
                except Exception as e:
                    log.debug(f"Failed to register {pool_addr} from subgraph: {e}")
                    skipped += 1
                
                # Brief pause to not overwhelm the system
                await asyncio.sleep(0.001)
            
            log.info(f"Bootstrap for {dex.name}: {registered} registered, {skipped} skipped")
            
        except Exception as e:
            log.error(f"Failed to bootstrap from subgraph for {dex.name}: {e}")
        
        log.info("Subgraph bootstrap complete")
        return True

    async def _balancer_bootstrap(self, dex) -> None:
        """Bootstrap Balancer V2 pools from the maintained API and verify on-chain state."""
        adapter = BalancerV2Adapter(self._w3, dex)
        try:
            refs = await adapter.discover_all(min_tvl_usd=MIN_LIQUIDITY_USD)
            seen = set()
            registered = 0
            for ref in refs:
                key = (ref.address.lower(), ref.token0, ref.token1)
                if key in seen:
                    continue
                seen.add(key)
                await register_new_pool(
                    self._w3, self._graph, self._cache, self._graph_client,
                    ref.address, dex.name, 2, 0,
                    token0=ref.token0, token1=ref.token1,
                    protocol="balancer_v2", metadata=ref.metadata,
                )
                registered += 1
                if registered % 100 == 0:
                    await asyncio.sleep(0)
            log.info(f"Balancer bootstrap: {registered} pool directions considered")
        except Exception as e:
            log.warning(f"Balancer bootstrap failed: {e}")

    async def _curve_bootstrap(self, dex) -> None:
        """Index Curve pools through Curve's maintained API, then verify state on-chain."""
        adapter = CurveAdapter(self._w3, dex)
        try:
            refs = await adapter.discover_all(min_tvl_usd=MIN_LIQUIDITY_USD)
            # De-duplicate directional refs by (pool, i, j) while retaining only
            # pools that can participate in our anchor-token graph.
            seen = set()
            registered = 0
            for ref in refs:
                key = (ref.address.lower(), ref.metadata.get("i"), ref.metadata.get("j"))
                if key in seen:
                    continue
                seen.add(key)
                await register_new_pool(
                    self._w3, self._graph, self._cache, self._graph_client,
                    ref.address, dex.name, 2, 0,
                    token0=ref.token0, token1=ref.token1,
                    protocol="curve", metadata=ref.metadata,
                )
                registered += 1
                if registered % 50 == 0:
                    await asyncio.sleep(0)
            log.info(f"Curve bootstrap: {registered} pool directions considered")
        except Exception as e:
            log.warning(f"Curve bootstrap failed: {e}")

    async def _syncswap_log_worker(self, dex) -> None:
        """Index SyncSwap pools using its PoolCreated factory event."""
        topic = self._w3.keccak(text="PoolCreated(address,address,address)").hex()
        cursor = max(dex.deploy_block, self._cache.get_v2_cursor(f"syncswap:{dex.factory}"))
        while self.running:
            try:
                current = await asyncio.get_event_loop().run_in_executor(None, lambda: self._w3.eth.block_number)
                if cursor >= current:
                    await asyncio.sleep(5); continue
                to_block = min(cursor + CRAWLER_V3_CHUNK - 1, current)
                logs = await asyncio.get_event_loop().run_in_executor(None, lambda: self._w3.eth.get_logs({"fromBlock": cursor, "toBlock": to_block, "address": self._w3.to_checksum_address(dex.factory), "topics": [topic]}))
                from eth_utils import to_checksum_address
                for raw in logs:
                    try:
                        token0 = to_checksum_address("0x" + raw["topics"][1].hex()[-40:])
                        token1 = to_checksum_address("0x" + raw["topics"][2].hex()[-40:])
                        from eth_abi import decode
                        pool = to_checksum_address(decode(["address"], raw["data"])[0])
                        await register_new_pool(self._w3, self._graph, self._cache, self._graph_client, pool, dex.name, 2, dex.fee_bps, token0=token0, token1=token1, protocol="syncswap")
                    except Exception as e:
                        log.debug(f"SyncSwap event decode failed: {e}")
                cursor = to_block + 1
                self._cache.set_v2_cursor(f"syncswap:{dex.factory}", cursor)
                await asyncio.sleep(CRAWLER_TICK_SLEEP)
            except asyncio.CancelledError:
                return
            except Exception as e:
                log.warning(f"SyncSwap worker error: {e}")
                await asyncio.sleep(5)

    async def _aerodrome_log_worker(self, dex) -> None:
        """Track Aerodrome PoolCreated events without assuming Uniswap V2 ABI."""
        # Event signature: PoolCreated(address,address,bool,address,uint256).
        # indexed: token0, token1. data: stable (bool), pool (address), length (uint256, unused).
        from eth_utils import to_checksum_address
        from eth_abi import decode as eth_abi_decode
        topic = self._w3.keccak(text="PoolCreated(address,address,bool,address,uint256)").hex()
        cursor = max(dex.deploy_block, self._cache.get_v2_cursor(f"aerodrome:{dex.factory}"))
        while self.running:
            try:
                current = await asyncio.get_event_loop().run_in_executor(None, lambda: self._w3.eth.block_number)
                if cursor >= current:
                    await asyncio.sleep(5); continue
                to_block = min(cursor + CRAWLER_V3_CHUNK - 1, current)
                logs = await asyncio.get_event_loop().run_in_executor(None, lambda: self._w3.eth.get_logs({"fromBlock": cursor, "toBlock": to_block, "address": self._w3.to_checksum_address(dex.factory), "topics": [topic]}))
                for raw in logs:
                    # The event already gives us the pool address and its
                    # stable/volatile flag directly — no need to re-derive
                    # either via extra factory.getPool() calls (as a
                    # previous version of this worker did, spending 2 extra
                    # RPC round-trips per pool to re-find what the log
                    # already told it).
                    try:
                        token0 = to_checksum_address("0x" + raw["topics"][1].hex()[-40:])
                        token1 = to_checksum_address("0x" + raw["topics"][2].hex()[-40:])
                        stable, pool, _length = eth_abi_decode(["bool", "address", "uint256"], raw["data"])
                        pool = to_checksum_address(pool)
                        await register_new_pool(
                            self._w3, self._graph, self._cache, self._graph_client,
                            pool, dex.name, 2, dex.fee_bps,
                            token0=token0, token1=token1, protocol=dex.protocol,
                            metadata={"stable": bool(stable)},
                        )
                    except Exception as e:
                        log.debug(f"Aerodrome log decode failed: {e}")
                cursor = to_block + 1
                self._cache.set_v2_cursor(f"aerodrome:{dex.factory}", cursor)
                await asyncio.sleep(CRAWLER_TICK_SLEEP)
            except asyncio.CancelledError:
                return
            except Exception as e:
                log.warning(f"Aerodrome worker error: {e}")
                await asyncio.sleep(5)

    async def _metadata_backfill_loop(self) -> None:
        """Periodically backfill missing token metadata from subgraphs."""
        log.info("Starting metadata backfill loop...")
        while self.running:
            try:
                # 1. Identify tokens in graph missing metadata (decimals or symbol)
                unknown_tokens = [
                    t for t in self._graph.tokens 
                    if t not in self._graph.token_metadata or not self._graph.token_metadata[t].get("symbol")
                ]
                
                if unknown_tokens:
                    # Batch fetch in chunks of 50 to avoid huge queries
                    chunk_size = 50
                    for i in range(0, len(unknown_tokens), chunk_size):
                        chunk = unknown_tokens[i:i + chunk_size]
                        # Use uniswap_v3 as primary source for token info
                        # subgraph = ["uniswap_v3", "uniswap_v2", "uniswap_v3_ext", "uniswap_v2_alt", "uniswap_v3_alt"]
                        results = await self._graph_client.get_tokens_data("uniswap_v3_ext", chunk)
                        for t_data in results:
                            usd_price = float(t_data.get("lastPriceUSD") or 0)
                            derived_eth = float(t_data.get("derivedETH") or 0)
                            
                            self._graph.update_token_metadata(t_data["id"], {
                                "symbol": t_data.get("symbol"),
                                "decimals": int(t_data.get("decimals") or 18),
                                "derived_eth": derived_eth,
                                "usd_price": usd_price if usd_price > 0 else None
                            })
                            # Feed into Oracle
                            if self._price_oracle and usd_price > 0:
                                self._price_oracle.set_dex_price(t_data["id"], usd_price)
                        await asyncio.sleep(5) # rate limit prevention

                # 2. Wait 5 minutes before next check
                await asyncio.sleep(300)
            except Exception as e:
                log.debug(f"Metadata backfill error: {e}")
                await asyncio.sleep(60)
    
    async def stop(self) -> None:
        self.running = False
        await self._graph_client.close()
    
    @property
    def status(self) -> dict:
        """Get crawler status."""
        v3_pcts = []
        for dex in self._chain.dexes:
            if dex.version == 3 and dex.deploy_block > 0:
                target = self._v3_target.get(dex.factory.lower(), 0)
                if target > dex.deploy_block:
                    cursor = self._cache.get_v3_cursor(dex.factory, dex.deploy_block)
                    total = max(1, target - dex.deploy_block)
                    done = max(0, cursor - dex.deploy_block)
                    v3_pcts.append(min(100.0, done / total * 100))
        
        avg_v3_pct = sum(v3_pcts) / len(v3_pcts) if v3_pcts else 0.0
        
        return {
            "v2_discovered": self.v2_discovered,
            "v3_discovered": self.v3_discovered,
            "v2_filtered": self.v2_filtered,
            "v3_filtered": self.v3_filtered,
            "stale_refreshed": self.stale_refreshed,
            "v3_scan_pct": round(avg_v3_pct, 1),
            "total_cached": self._cache.pool_count(),
            "running": self.running,
            "event_discovery_queue": self._event_discovery_queue.qsize(),
            "event_discovery_enqueued": self.event_discovery_enqueued,
            "event_discovery_processed": self.event_discovery_processed,
            "event_discovery_dropped": self.event_discovery_dropped,
        }
    
    # The V2 index-scanning worker (_v2_worker, allPairsLength()/allPairs(i)
    # enumeration) was retired by DSS-WO-ENG-017 §4B: it was a second,
    # strictly more expensive implementation of the SAME discovery job the
    # started _v2_log_worker performs (one get_logs call finds many new
    # pairs; index-scanning needs one RPC call per pair), and nothing —
    # config, CLI or code — could activate it. PairCreated-based discovery
    # plus the event-discovery worker below are the single V2 discovery
    # responsibility.
    async def _v2_log_worker(self, factory_addr: str, dex_name: str, fee_bps: int, deploy_block: int) -> None:
        """V2 Discovery via PairCreated events."""
        log.info(f"V2 log worker started: {dex_name}")
        factory = self._w3.eth.contract(
            address=self._w3.to_checksum_address(factory_addr),
            abi=UNISWAP_V2_FACTORY_ABI,
        )
        
        cursor = self._cache.get_v3_cursor(f"{factory_addr}_v2l", deploy_block)
        
        while self.running:
            try:
                current = await asyncio.get_event_loop().run_in_executor(None, lambda: self._w3.eth.block_number)
                if cursor >= current:
                    await asyncio.sleep(30)
                    continue
                
                from_block = cursor
                to_block = min(cursor + CRAWLER_V3_CHUNK - 1, current)
                
                try:
                    logs = await asyncio.get_event_loop().run_in_executor(
                        None, lambda: factory.events.PairCreated.get_logs(fromBlock=from_block, toBlock=to_block)
                    )
                    for l in logs:
                        pair_addr = l["args"]["pair"].lower()
                        if not self._cache.has_pool(pair_addr):
                            await register_new_pool(
                                self._w3, self._graph, self._cache, self._graph_client,
                                pair_addr, dex_name, 2, fee_bps
                            )
                            self.v2_discovered += 1
                except Exception as e:
                    log.debug(f"V2 log worker {dex_name} error: {e}")
                
                cursor = to_block + 1
                self._cache.set_v3_cursor(f"{factory_addr}_v2l", cursor)
                await asyncio.sleep(CRAWLER_TICK_SLEEP)
            except Exception as e:
                log.warning(f"V2 log worker major error {dex_name}: {e}")
                await asyncio.sleep(10)

    async def _v3_worker(self, factory_addr: str, dex_name: str, deploy_block: int) -> None:
        log.info(f"V3 worker started: {dex_name} from block {deploy_block}")
        factory = self._w3.eth.contract(
            address=self._w3.to_checksum_address(factory_addr),
            abi=UNISWAP_V3_FACTORY_ABI,
        )
        
        cursor = self._cache.get_v3_cursor(factory_addr, deploy_block)
        
        while self.running:
            try:
                current = await asyncio.get_event_loop().run_in_executor(None, lambda: self._w3.eth.block_number)
                if cursor >= current:
                    await asyncio.sleep(30)
                    continue
                
                from_block = cursor
                to_block = min(cursor + CRAWLER_V3_CHUNK - 1, current)
                
                try:
                    logs = await asyncio.get_event_loop().run_in_executor(
                        None, lambda: factory.events.PoolCreated.get_logs(fromBlock=from_block, toBlock=to_block)
                    )
                    for l in logs:
                        pool_addr = l["args"]["pool"].lower()
                        if not self._cache.has_pool(pool_addr):
                            await register_new_pool(
                                self._w3, self._graph, self._cache, self._graph_client,
                                pool_addr, dex_name, 3, l["args"]["fee"] // 100,
                                token0=l["args"]["token0"].lower(),
                                token1=l["args"]["token1"].lower()
                            )
                            self.v3_discovered += 1
                except Exception as e:
                    log.debug(f"V3 worker {dex_name} logs error: {e}")
                
                cursor = to_block + 1
                self._cache.set_v3_cursor(factory_addr, cursor)
                await asyncio.sleep(CRAWLER_TICK_SLEEP)
            except Exception as e:
                log.warning(f"V3 worker major error {dex_name}: {e}")
                await asyncio.sleep(10)

    async def _garbage_collector(self) -> None:
        """
        Periodically garbage-collects abandoned pools from memory and disk cache
        to prevent RAM ballooning over continuous 24/7 uptime.
        """
        log.info("Garbage collector task started")
        while self.running:
            try:
                # Wait 1 hour between GC sweeps
                for _ in range(60): # Sleep 60 * 60s in chunks to allow fast shutdown
                    if not self.running: return
                    await asyncio.sleep(60)
                
                if not self.running: return

                # Prune pools inactive for 14 days (1,209,600 seconds)
                pruned_addrs = self._cache.prune_stale_pools(max_age_seconds=1209600)
                
                # Prune from memory-graph
                for addr in pruned_addrs:
                    self._graph.remove_pool(addr)
                    
            except asyncio.CancelledError:
                return
            except Exception as e:
                log.warning(f"Garbage collector runtime error: {e}")
                await asyncio.sleep(60)

    async def _authoritative_tvl_loop(self) -> None:
        """Periodically refresh GeckoTerminal's authoritative TVL and prune dead pools.

        Reserve/liquidity refreshes are on-chain and frequent; true USD TVL is an
        external-index value and is therefore refreshed on a slower cadence.
        The Gecko client itself caches responses, preventing repeated HTTP calls.
        """
        gecko = __import__("utils.gecko_terminal", fromlist=["GeckoTerminal"]).GeckoTerminal()
        while self.running:
            try:
                addresses = list(self._cache._pools.keys())[:50]
                for addr in addresses:
                    if not self.running:
                        return
                    entry = self._cache.get_pool(addr)
                    if not entry:
                        continue
                    try:
                        tvl = await asyncio.get_running_loop().run_in_executor(
                            None, gecko.pool_tvl_usd, CHAIN_ID, addr, None
                        )
                        if tvl is None:
                            continue
                        entry["tvl_usd"] = tvl
                        entry["tvl_source"] = "geckoterminal"
                        entry["tvl_updated_at"] = time.time()
                        self._cache.set_pool(addr, entry)
                        edges = self._graph.get_edges_for_pool(addr)
                        if tvl <= MIN_LIQUIDITY_USD:
                            self._graph.remove_pool(addr)
                            self._cache.mark_below_threshold(addr)
                        else:
                            for edge in edges:
                                edge.tvl_usd = tvl
                                edge.metadata = {**(edge.metadata or {}), "tvl_source": "geckoterminal", "tvl_updated_at": entry["tvl_updated_at"]}
                    except Exception as exc:
                        log.debug("Gecko TVL refresh failed %s: %s", addr[:10], exc)
                    await asyncio.sleep(0)
                self._cache.save_if_dirty()
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.warning("Authoritative TVL loop error: %s", exc)
                await asyncio.sleep(30)

    async def _stale_refresher(self) -> None:
        """
        Refresh stale pool reserves with Tiered Priority:
        1. High TVL pools (>100k) refresh often
        2. Pending pools (Waiting Room) refresh to see if price is now available
        3. Low TVL pools refresh less often
        """
        log.info("Tiered stale refresher started")
        
        while self.running:
            try:
                # 1. Prioritize Pending Pools (Waiting Room)
                pending = self._cache.get_pending_pools()[:15]
                if pending:
                    log.debug(f"Waiting Room: checking {len(pending)} pending pools using batched Subgraph rescue...")
                    await self._batch_subgraph_rescue(pending)
                    for addr in pending:
                        await self._refresh_and_update(addr)
                    await asyncio.sleep(CRAWLER_TICK_SLEEP)

                # 2. High TVL Pools (> $10k)
                high_tvl = self._cache.stale_pools(min_tvl=10000)[:20]
                if high_tvl:
                    for addr in high_tvl:
                        await self._refresh_and_update(addr)
                        await asyncio.sleep(CRAWLER_TICK_SLEEP)
                
                # 3. Rest of the stale pools
                others = self._cache.stale_pools()[:20]
                if not others and not pending and not high_tvl:
                    await asyncio.sleep(STALE_REFRESH_INTERVAL)
                    continue

                for addr in others:
                    if not self.running: return
                    await self._refresh_and_update(addr)
                    await asyncio.sleep(CRAWLER_TICK_SLEEP)
                
                self._cache.save_if_dirty()
            
            except Exception as e:
                log.warning(f"Stale refresher error: {e}")
                await asyncio.sleep(10)

    async def _refresh_and_update(self, addr: str):
        """Helper to refresh a single pool's reserves and update graph."""
        entry = self._cache.get_pool(addr)
        if not entry: return
        
        ver = entry.get("version", 2)
        protocol = entry.get("protocol", "")
        try:
            if protocol == "curve":
                from registry import update_pool_reserves
                await asyncio.get_event_loop().run_in_executor(None, update_pool_reserves, self._w3, self._graph, addr, self._cache)
                self.stale_refreshed += 1
                return
            if ver == 2:
                r0, r1, sqrt, liq = await asyncio.get_event_loop().run_in_executor(
                    None, self._refresh_v2_reserves, addr
                )
            else:
                r0, r1, sqrt, liq = await asyncio.get_event_loop().run_in_executor(
                    None, self._refresh_v3_reserves, addr
                )
            
            if r0 is not None or sqrt is not None:
                # If it was pending, check if we can now determine TVL
                was_pending = entry.get("is_pending", False)
                self._cache.update_reserves(addr, r0 or 0, r1 or 0, sqrt or 0, liq or 0)
                
                # Force TVL re-estimate
                if ver == 2:
                    tvl = estimate_tvl_v2(entry["token0"], entry["token1"], r0 or 0, r1 or 0, dex=entry.get("dex"))
                else:
                    tvl = estimate_tvl_v3(entry["token0"], entry["token1"], sqrt or 0, liq or 0, dex=entry.get("dex"))
                
                if tvl > 0:
                    entry["tvl_usd"] = tvl
                    entry["is_pending"] = False # No longer pending
                    self._cache.set_pool(addr, entry)
                    if was_pending:
                        log.info(f"Pool {addr[:10]} graduated from Waiting Room (TVL: ${tvl:,.0f})")

                self._update_graph_reserves(addr, entry, r0 or 0, r1 or 0, sqrt or 0, liq or 0)
                self.stale_refreshed += 1
        except Exception as e:
            log.debug(f"Refresh error {addr[:10]}: {e}")

    async def _batch_subgraph_rescue(self, addresses: list[str]) -> None:
        """Query richer subgraphs to see if pending pools are actually high-TVL in batches."""
        try:
            grouped = {}
            for addr in addresses:
                entry = self._cache.get_pool(addr)
                if not entry: continue
                ver = entry.get("version", 2)
                dex = entry.get("dex", "")
                
                if "sushi" in dex.lower():
                    subgraph = "sushiswap_v2"
                else:
                    subgraph = f"uniswap_v{ver}"
                grouped.setdefault(subgraph, []).append(addr.lower())

            for subgraph, addrs in grouped.items():
                results = await self._graph_client.get_pools_data(subgraph, addrs)
                
                # FALLBACK to EXT only for V3 TVL rescue if standard is empty
                if not results and "v3" in subgraph:
                     results = await self._graph_client.get_pools_data("uniswap_v3_ext", addrs)

                if not results:
                    continue

                for data in results:
                    addr = data["id"].lower()
                    entry = self._cache.get_pool(addr)
                    if not entry: continue
                    
                    tvl_usd = float(data.get("totalValueLockedUSD") or data.get("reserveUSD") or 0)
                    t0_price = float(data.get("token0Price") or 0)
                    t1_price = float(data.get("token1Price") or 0)

                    if tvl_usd >= MIN_LIQUIDITY_USD:
                        log.research(f"BATCH RESCUE | Pool {addr[:10]} confirmed via Subgraph TVL: ${tvl_usd:,.0f} | Prices: {t0_price:.4f}/{t1_price:.4f}")
                        entry["tvl_usd"] = tvl_usd
                        entry["token0_price"] = t0_price
                        entry["token1_price"] = t1_price
                        entry["is_pending"] = False 
                        self._cache.set_pool(addr, entry)
                        
                        # Metadata backfill
                        tokens = data.get("inputTokens", [])
                        if not tokens and "token0" in data:
                            tokens = [data["token0"], data["token1"]]
                            
                        for t in tokens:
                            u_price = float(t.get("lastPriceUSD") or 0)
                            derived_eth = float(t.get("derivedETH") or 0)
                            if not u_price and derived_eth and NATIVE_PRICE_USD:
                                u_price = derived_eth * NATIVE_PRICE_USD
                                
                            self._graph.update_token_metadata(t["id"], {
                                "symbol": t.get("symbol"),
                                "decimals": int(t.get("decimals") or 18),
                                "usd_price": u_price if u_price > 0 else None,
                                "derived_eth": derived_eth or (u_price / NATIVE_PRICE_USD if NATIVE_PRICE_USD > 0 else 0)
                            })
                            if self._price_oracle and u_price > 0:
                                self._price_oracle.set_dex_price(t["id"], u_price)
        except Exception as e:
            log.debug(f"Batch subgraph rescue failed: {e}")
    
    # ═══════════════════════════════════════════════════════════════════════════════
    # FETCH HELPERS
    # ═══════════════════════════════════════════════════════════════════════════════
    
    
    def _refresh_v2_reserves(self, addr: str):
        try:
            pair = self._w3.eth.contract(
                address=self._w3.to_checksum_address(addr),
                abi=UNISWAP_V2_PAIR_ABI,
            )
            r0, r1, _ = pair.functions.getReserves().call()
            return r0, r1, 0, 0
        except:
            return None, None, None, None
    
    def _refresh_v3_reserves(self, addr: str):
        try:
            pool = self._w3.eth.contract(
                address=self._w3.to_checksum_address(addr),
                abi=UNISWAP_V3_POOL_ABI,
            )
            slot0 = pool.functions.slot0().call()
            liq = pool.functions.liquidity().call()
            return 0, 0, slot0[0], liq
        except:
            return None, None, None, None
    
    # ═══════════════════════════════════════════════════════════════════════════════
    # POOL REGISTRATION
    # ═══════════════════════════════════════════════════════════════════════════════
    
    
    def _update_graph_reserves(self, addr: str, entry: dict, r0: int, r1: int, sqrt: int, liq: int) -> None:
        """Update reserves in graph after stale refresh."""
        t0 = entry["token0"]
        t1 = entry["token1"]
        dex = entry["dex"]
        ver = entry["version"]
        fee = entry["fee_bps"]
        
        if ver == 2:
            tvl = estimate_tvl_v2(t0, t1, r0, r1, dex=dex)
        else:
            tvl = estimate_tvl_v3(t0, t1, sqrt, liq, dex=dex)
        
        if not is_above_min_liquidity(tvl, MIN_LIQUIDITY_USD):
            self._graph.remove_pool(addr)
            self._cache.mark_below_threshold(addr)
            return
        
        if ver == 2:
            ea = PoolEdge(addr, dex, t0, t1, r0, r1, fee, 2, tvl_usd=tvl)
            eb = PoolEdge(addr, dex, t1, t0, r1, r0, fee, 2, tvl_usd=tvl)
        else:
            ea = PoolEdge(addr, dex, t0, t1, 0, 0, fee, 3, sqrt_price_x96=sqrt, liquidity=liq, tvl_usd=tvl, protocol="uniswap_v3", pool_token0=t0, pool_token1=t1)
            eb = PoolEdge(addr, dex, t1, t0, 0, 0, fee, 3, sqrt_price_x96=sqrt, liquidity=liq, tvl_usd=tvl, protocol="uniswap_v3", pool_token0=t0, pool_token1=t1)
        
        self._graph.add_or_update_pool(ea, eb)


