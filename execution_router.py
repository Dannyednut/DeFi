"""
Execution Router Module
=======================
Centralized execution system for routing opportunities from detectors 
and mempool through a unified pipeline with async workers, filtering, 
and result processing.
"""
from __future__ import annotations

import queue
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TYPE_CHECKING, Any, Callable
from dataclasses import dataclass
from enum import Enum

from config import execution_enabled, MIN_PROFIT_USD
from log import get_logger

if TYPE_CHECKING:
    from logger import Opportunity
    from tracker import OpportunityTracker
    from executor import ArbExecutor, ExecutionResult

log = get_logger("execution_router")


class OppSource(Enum):
    """Source of the opportunity."""
    DETECTOR_CYCLES = "cycles"
    DETECTOR_NEW_POOL = "new_pool"
    DETECTOR_CROSS_PROTO = "cross_proto"
    DETECTOR_LIQUIDATION = "liquidation"
    MEMPOOL = "mempool"
    BACKRUN = "backrun"


@dataclass
class RoutedOpportunity:
    """Wrapper for an opportunity with routing metadata."""
    opp: "Opportunity"
    source: OppSource
    priority: float  # Higher = more urgent
    received_at: float
    
    @property
    def fingerprint(self) -> str:
        from tracker import _fingerprint
        return _fingerprint(self.opp)


class ExecutionRouter:
    """
    Centralized execution router that manages:
    - Async execution worker threads
    - Opportunity queuing and deduplication
    - Priority-based filtering
    - Result processing and lifecycle updates
    - Batch execution coordination

    EXECUTION GATING (DSS-WO-ENG-015 R4): the router retains its existing
    responsibility for deciding whether opportunities enter the execution
    pipeline. It refuses normal execution while the master switch
    (EXECUTE_ONCHAIN) is disabled — read through ``config.execution_enabled()``
    at decision time, never a cached snapshot — and while the executor is
    not ready. The router is an OPERATIONAL control, not the only security
    boundary: direct calls to the executor, signer or relay are enforced
    independently at those boundaries.

    SERIAL EXECUTION INVARIANT (DSS-WO-ENG-017 §3B): exactly ONE execution
    worker ever calls ``executor.submit``. Signing/submission is
    deliberately serial: the executor fetches a fresh "pending" nonce from
    the RPC at transaction-build time, and with a single worker there is no
    concurrent nonce race and no need for a nonce-reservation layer (the
    unintegrated nonce-reservation utility was retired on that evidence).
    ``async_workers`` is clamped to 1 — concurrent execution workers are
    not supported and would double-spend the pending nonce.

    Usage:
        router = ExecutionRouter(tracker, executor)
        router.start()

        # From detectors
        router.submit_opportunity(opp, OppSource.DETECTOR_CYCLES)

        # From mempool
        router.submit_opportunity(opp, OppSource.MEMPOOL, priority=2.0)

        router.shutdown()
    """

    def __init__(
        self,
        tracker: "OpportunityTracker",
        executor: "ArbExecutor | None",
        *,
        # DSS-WO-ENG-018 WS-D: the ONE authoritative minimum-net-profit
        # policy is the env-configured MIN_PROFIT_USD (the same threshold the
        # detector screening and the canonical economics enrichment use) —
        # the old local 0.01 default silently diverged from it.
        min_profit_usd: float = MIN_PROFIT_USD,
        max_executions_per_block: int = 3,
        streaming_multiplier: float = 2.0,
        queue_size: int = 10,
        async_workers: int = 1,
    ):
        self.tracker = tracker
        self.executor = executor
        if self.executor is not None and getattr(self.executor, '_arb_exec', None) is None:
            log.warning("[ROUTER] Executor has no arb_exec contract configured")
        self.min_profit_usd = min_profit_usd
        self.streaming_threshold = min_profit_usd * streaming_multiplier
        self.max_executions = max_executions_per_block
        self.queue_size = queue_size

        # DSS-WO-ENG-017 §3B — enforce the serial-execution invariant:
        # signing/submission is deliberately single-worker (fresh "pending"
        # nonce per tx, no concurrent race). Any configured concurrency is
        # clamped to 1, loudly, rather than silently racing nonces.
        if int(async_workers) != 1:
            log.warning(
                "[ROUTER] async_workers=%s requested; execution is "
                "deliberately SERIAL (single worker, fresh pending nonce "
                "per transaction) — clamping to 1 (DSS-WO-ENG-017 §3B)",
                async_workers,
            )
            async_workers = 1
        
        # Execution state
        self._executed_count = 0
        self._executed_lock = threading.Lock()
        self._queued_opps: set[str] = set()  # Fingerprints of queued ops
        self._queued_lock = threading.Lock()
        
        # Threading primitives
        self._shutdown = threading.Event()
        self._execution_queue: queue.PriorityQueue = queue.PriorityQueue(maxsize=queue_size)
        self._execution_results: queue.Queue[tuple[RoutedOpportunity, Any]] = queue.Queue()
        
        # Worker threads — always the clamped value (see the serial-execution
        # invariant above); async_workers was already clamped to 1.
        self._async_workers = async_workers
        self._worker_threads: list[threading.Thread] = []
        self._result_thread: threading.Thread | None = None
        
    # ═══════════════════════════════════════════════════════════════════════════
    # Public API
    # ═══════════════════════════════════════════════════════════════════════════
    
    @property
    def execute_onchain(self) -> bool:
        """Whether this router currently routes opportunities into the
        execution pipeline: the executor must be ready AND the master
        execution switch must be enabled.

        DSS-WO-ENG-015 R4: this is re-evaluated at every access through
        ``config.execution_enabled()`` — the authoritative process read —
        so the decision is checked at the actual operation boundaries
        (arming, submission, batch gating), not merely at construction
        time. There is no second switch and no authorization object: the
        executor, signer and relay enforce the same switch independently
        at their own boundaries.
        """
        executor_ready = (
            self.executor is not None
            and getattr(self.executor, '_arb_exec', None) is not None
        )
        return executor_ready and execution_enabled()

    def start(self) -> None:
        """Start execution worker threads."""
        if not self.execute_onchain:
            if self.executor is None:
                log.warning("[ROUTER] Execution disabled (no executor)")
            elif getattr(self.executor, '_arb_exec', None) is None:
                log.warning("[ROUTER] Execution disabled (no arb_exec contract configured)")
            else:
                log.warning("[ROUTER] Execution disabled (EXECUTE_ONCHAIN is disabled)")
            return
            
        log.info(f"[ROUTER] Starting execution router | workers={self._async_workers}")
        self._shutdown.clear()
        
        # Start async execution workers
        for i in range(self._async_workers):
            t = threading.Thread(
                target=self._execution_worker,
                name=f"exec_worker_{i}",
                daemon=True
            )
            t.start()
            self._worker_threads.append(t)
        
        # Start result processor
        self._result_thread = threading.Thread(
            target=self._result_processor,
            name="result_processor",
            daemon=True
        )
        self._result_thread.start()
        
    def shutdown(self, timeout: float = 15.0) -> None:
        """Shutdown execution router gracefully."""
        log.info("[ROUTER] Shutting down execution router...")
        self._shutdown.set()
        
        # Wait for workers to finish
        for t in self._worker_threads:
            t.join(timeout=timeout / len(self._worker_threads) if self._worker_threads else timeout)
        
        if self._result_thread:
            self._result_thread.join(timeout=2.0)
            
        log.info("[ROUTER] Shutdown complete")
    
    def submit_opportunity(
        self, 
        opp: "Opportunity", 
        source: OppSource,
        *,
        priority: float = 1.0,
        bypass_queue: bool = False
    ) -> bool:
        """
        Submit an opportunity for execution consideration.
        
        Args:
            opp: The opportunity to execute
            source: Where this opp came from (detector, mempool, etc)
            priority: Execution priority multiplier (higher = more urgent)
            bypass_queue: If True and executor available, execute immediately
            
        Returns:
            True if opportunity was accepted for execution
        """
        if not self.execute_onchain:
            return False
        try:
            expected_chain = int(getattr(self.executor, "chain_id", opp.chain_id)) if self.executor else int(opp.chain_id)
            if int(opp.chain_id) != expected_chain:
                log.warning(f"[ROUTER] Chain mismatch | opp={opp.chain_id} executor={expected_chain}")
                return False
        except Exception:
            return False
        if not opp.metadata.get("execution_supported", True):
            log.debug("[ROUTER] Opportunity is not executable")
            return False
        if not opp.metadata.get("execution_simulated", False):
            log.debug("[ROUTER] Rejected quote-only opportunity: exact execution simulation missing")
            return False
            
        # Phase 9: gate on execution-aware net profit when available.
        economic_net = opp.metadata.get("execution_economics", {}).get("deterministic_net_token")
        if economic_net is not None and int(economic_net) <= 0:
            return False
        if opp.net_profit_usd < self.min_profit_usd and opp.estimated_profit_usd < self.min_profit_usd:
            return False
            
        # Check execution limit
        with self._executed_lock:
            if self._executed_count >= self.max_executions:
                return False
        
        routed = RoutedOpportunity(
            opp=opp,
            source=source,
            priority=priority,
            received_at=time.time()
        )
        
        fp = routed.fingerprint
        
        # Deduplication check
        with self._queued_lock:
            if fp in self._queued_opps:
                log.debug(f"[ROUTER] Opp already queued | fp={fp[:8]}")
                return False
        
        # High priority = immediate async streaming execution
        is_backrun = source == OppSource.BACKRUN or source == OppSource.MEMPOOL and bool(opp.metadata.get("is_backrun"))
        if is_backrun or opp.estimated_profit_usd >= self.streaming_threshold:
            try:
                priority_key = -float(priority) - (1000.0 if is_backrun else 0.0)
                self._execution_queue.put_nowait((priority_key, routed.received_at, routed))
                with self._queued_lock:
                    self._queued_opps.add(fp)
                log.info(
                    f"[ROUTER] STREAMING | {source.value} | "
                    f"profit=${opp.estimated_profit_usd:.4f} | fp={fp[:8]}"
                )
                return True
            except queue.Full:
                log.warning("[ROUTER] Execution queue full, skipping streaming")
                return False
        
        # Lower priority (non-streaming) opportunities are NOT queued and
        # NOT batch-processed: nothing in the runtime picks them up for
        # execution (main.process_block routes every ready opportunity
        # through submit_opportunity and never calls the batch method;
        # the legacy Exec multiCall batch path is deliberately dormant —
        # its individual call-failure behaviour is not equivalent to
        # atomic batch execution, DSS-WO-ENG-016 §6). They remain tracked
        # only (lifecycle/logging via tracker.process_block). Returning
        # False states that disposition honestly: the opportunity was not
        # accepted for execution.
        return False
    
    def submit_batch_opportunities(
        self, 
        opps: list["Opportunity"], 
        source: OppSource,
        block_number: int
    ) -> list["Opportunity"]:
        """
        Submit multiple opportunities for batch execution.
        Returns list of opportunities that were NOT executed (for tracking).

        DSS-WO-ENG-016 §6: this method currently has NO production caller —
        main.process_block routes every ready opportunity through
        submit_opportunity() only. The Exec.multiCall batch path it drives
        is deliberately dormant: multiCall applies calls independently, so
        one failed call does not revert the others — that is not atomic
        batch execution. Do not re-enable it as the disposition of
        lower-priority opportunities without a deliberate safety review.
        """
        if not self.execute_onchain or not opps:
            return opps
            
        # Filter out already queued and low profit
        eligible = []
        for opp in opps:
            fp = self._fingerprint(opp)
            with self._queued_lock:
                if fp in self._queued_opps:
                    continue
            economic_net = opp.metadata.get("execution_economics", {}).get("deterministic_net_token")
            if (economic_net is None or int(economic_net) > 0) and (opp.net_profit_usd >= self.min_profit_usd or opp.estimated_profit_usd >= self.min_profit_usd) and opp.metadata.get("execution_supported", True) and opp.metadata.get("execution_simulated", False):
                eligible.append(opp)
        
        if not eligible:
            return []
            
        # Execute batch
        executed = self._execute_batch(eligible, block_number)
        
        # Return non-executed for tracking
        # executed_fps = {self._fingerprint(o) for o in executed}
        # return [o for o in opps if self._fingerprint(o) not in executed_fps]
        return executed
    
    def process_results(self) -> int:
        """
        Process any pending async execution results.
        Called periodically (e.g., between blocks) to update lifecycle.
        
        Returns:
            Number of results processed
        """
        processed = 0
        while not self._execution_results.empty():
            try:
                routed, result = self._execution_results.get_nowait()
                self._handle_result(routed, result)
                processed += 1
            except queue.Empty:
                break
        return processed
    
    def get_stats(self) -> dict:
        """Get current execution statistics."""
        with self._executed_lock:
            executed = self._executed_count
        with self._queued_lock:
            queued = len(self._queued_opps)
        return {
            "executed_count": executed,
            "queued_count": queued,
            "queue_size": self._execution_queue.qsize(),
            "results_pending": self._execution_results.qsize(),
            "execute_onchain": self.execute_onchain,
        }
    
    def reset_block_counter(self) -> None:
        """Reset per-block execution counter. Called at start of new block."""
        with self._executed_lock:
            old_count = self._executed_count
            self._executed_count = 0
        if old_count > 0:
            log.debug(f"[ROUTER] Reset block counter | previous={old_count}")
    
    # ═══════════════════════════════════════════════════════════════════════════
    # Internal Methods
    # ═══════════════════════════════════════════════════════════════════════════
    
    def _execution_worker(self) -> None:
        """Background worker that processes queued opportunities."""
        while not self._shutdown.is_set():
            try:
                item = self._execution_queue.get(timeout=0.1)
                if item is None:
                    continue
                _, _, routed = item
                
                # Check if we've hit the limit
                with self._executed_lock:
                    if self._executed_count >= self.max_executions:
                        continue
                
                # Execute
                if self.executor:
                    result = self.executor.submit(routed.opp)
                    self._execution_results.put((routed, result))
                    
            except queue.Empty:
                continue
            except Exception as e:
                log.error(f"[ROUTER] Execution worker error: {e}")
    
    def _result_processor(self) -> None:
        """Background thread that processes execution results continuously."""
        log.info("[ROUTER] Result processor started")
        while not self._shutdown.is_set():
            try:
                routed, result = self._execution_results.get(timeout=0.1)
                self._handle_result(routed, result)
            except queue.Empty:
                time.sleep(0.05)
                continue
            except Exception as e:
                log.error(f"[ROUTER] Result processor error: {e}")
                log.debug(traceback.format_exc())
    
    def _handle_result(
        self, 
        routed: RoutedOpportunity, 
        result: "ExecutionResult | None"
    ) -> None:
        """Process a single execution result."""
        opp = routed.opp
        fp = routed.fingerprint
        
        # Remove from queued set
        with self._queued_lock:
            self._queued_opps.discard(fp)
        
        if not result:
            return
            
        # Update execution count — DSS-WO-ENG-018 WS-E: ONLY a CONFIRMED
        # execution (on-chain receipt with status 1) counts as executed. A
        # relay acceptance alone (outcome="submitted") is distinguishable
        # from inclusion and never counts, and the lifecycle is not closed
        # as EXECUTED for it.
        with self._executed_lock:
            if result.success and getattr(result, "outcome", "") == "confirmed":
                self._executed_count += 1
        
        if not result.success:
            if getattr(result, "outcome", "") == "submitted":
                log.info(
                    f"[ROUTER] SUBMITTED (inclusion unconfirmed) | {routed.source.value} | "
                    f"tx={getattr(result, 'tx_hash', '')[:16] if hasattr(result, 'tx_hash') else 'N/A'} | fp={fp[:8]}"
                )
            return
            
        # Calculate actual owner/operator profit from CONFIRMED execution
        # evidence only (DSS-WO-ENG-018 WS-E): the DONE event's gross profit,
        # minus the builder tip the contract actually paid on the WETH-profit
        # path, with the actual gas expenditure (gasUsed × effectiveGasPrice)
        # accounted separately — never the preflight quote.
        actual_profit_usd = 0.0
        confirmed_gross = getattr(result, "gross_profit_confirmed_wei", None)
        done_token = getattr(result, "done_profit_token", None) or (opp.tokens[0] if opp.tokens else None)
        if result.outcome == "confirmed" and confirmed_gross is not None and done_token:
            from tvl import token_price, token_decimals
            token_price_usd = token_price(done_token) or 0.0
            decimals = token_decimals(done_token)
            if token_price_usd > 0 and decimals:
                owner_net_wei = getattr(result, "owner_net_pnl_token_wei", None)
                if owner_net_wei is None:
                    owner_net_wei = confirmed_gross
                actual_profit_usd = (owner_net_wei / (10 ** decimals)) * token_price_usd
                gas_native_wei = getattr(result, "gas_expenditure_native_wei", None) or 0
                native_price = token_price(self._native_token_for(opp)) or 0.0
                if native_price > 0:
                    gas_usd = (gas_native_wei / 1e18) * native_price
                    actual_profit_usd -= gas_usd
        
        # Close in lifecycle
        block_number = getattr(result, 'block_number', 0) or 0
        self.tracker.close_executed(opp, block_number, result, actual_profit_usd)
        
        log.info(
            f"[ROUTER] EXECUTED | {routed.source.value} | "
            f"tx={result.tx_hash[:16] if hasattr(result, 'tx_hash') else 'N/A'} | "
            f"profit=${actual_profit_usd:.4f} | fp={fp[:8]}"
        )

    def _native_token_for(self, opp) -> str:
        """The chain's wrapped-native token for gas valuation (WS-E)."""
        try:
            from config import get_chain
            return get_chain(int(opp.chain_id)).wrapped_native
        except Exception:
            return ""
    
    def _execute_batch(
        self, 
        opps: list["Opportunity"], 
        block_number: int
    ) -> ExecutionResult: # list["Opportunity"]:
        """Execute a batch of opportunities in parallel."""
        if not self.executor or not opps:
            return []

        
        result = self.executor.submit_batch(opps, block_number)
        if result.success:
            log.info(
                f"[ROUTER] BATCH_EXEC | tx={result.tx_hash[:16] if hasattr(result, 'tx_hash') else 'N/A'} | "
                f"profit=${result.profit_usd:.4f}"
            )
            if result.summary and result.summary.successful:
                for opp in opps:
                    self.tracker.close_executed(opp, block_number, result, result.profit_usd)
            return result
        else:
            log.error(f"[ROUTER] Batch exec error: {result.error}")
            return None


            
        # executed: list["Opportunity"] = []
        
        # def _exec_single(opp: "Opportunity") -> tuple["Opportunity", Any]:
        #     try:
        #         result = self.executor.submit(opp)
        #         return opp, result
        #     except Exception as e:
        #         log.error(f"[ROUTER] Batch exec error: {e}")
        #         return opp, None
        
        # # Execute in parallel with limited workers
        # with ThreadPoolExecutor(max_workers=3) as pool:
        #     # Limit to max_executions remaining
        #     with self._executed_lock:
        #         remaining = self.max_executions - self._executed_count
            
        #     to_execute = opps[:max(0, remaining)]
        #     futures = {pool.submit(_exec_single, o): o for o in to_execute}
            
        #     for future in as_completed(futures):
        #         opp, result = future.result()
                
        #         if result and result.success:
        #             # Calculate profit
        #             actual_profit_usd = 0.0
        #             if result.profit_wei > 0 and opp.tokens:
        #                 from tvl import token_price
        #                 root_token = opp.tokens[0]
        #                 token_price_usd = token_price(root_token)
        #                 if token_price_usd > 0:
        #                     actual_profit_usd = (result.profit_wei / 1e18) * token_price_usd
                    
        #             # Close in lifecycle
        #             self.tracker.close_executed(opp, block_number, result, actual_profit_usd)
                    
        #             with self._executed_lock:
        #                 self._executed_count += 1
                    
        #             executed.append(opp)
                    
        #             log.info(
        #                 f"[ROUTER] BATCH_EXEC | tx={result.tx_hash[:16] if hasattr(result, 'tx_hash') else 'N/A'} | "
        #                 f"profit=${actual_profit_usd:.4f}"
        #             )
        
        # return executed
    
    @staticmethod
    def _fingerprint(opp: "Opportunity") -> str:
        from tracker import _fingerprint
        return _fingerprint(opp)


# ═══════════════════════════════════════════════════════════════════════════
# Convenience Functions
# ═══════════════════════════════════════════════════════════════════════════

def create_router(
    tracker: "OpportunityTracker",
    executor: "ArbExecutor | None",
    config: dict | None = None,
) -> ExecutionRouter:
    """Factory function to create execution router from config.

    DSS-WO-ENG-015 R4: whether execution may proceed is decided by the
    master execution switch in the REAL process environment
    (``config.execution_enabled()``), never by a config dict. A config
    entry named EXECUTE_ONCHAIN is accepted only for backward-compatible
    call sites and is ignored for the gating decision (an explicit warning
    is logged when it is present, so an operator relying on the old
    boolean sees why nothing executes).
    """
    cfg = config or {}
    if "EXECUTE_ONCHAIN" in cfg:
        log.warning(
            "[ROUTER] config contains EXECUTE_ONCHAIN=%s, but the master "
            "execution switch is the EXECUTE_ONCHAIN PROCESS ENVIRONMENT "
            "setting — a config-dict entry does not gate execution",
            cfg["EXECUTE_ONCHAIN"],
        )
    return ExecutionRouter(
        tracker=tracker,
        executor=executor,
        # DSS-WO-ENG-018 WS-D: the authoritative threshold is the env-
        # configured MIN_PROFIT_USD; a config-dict override may still pass
        # one explicitly, but the default no longer silently diverges.
        min_profit_usd=cfg.get("MIN_PROFIT_USD", MIN_PROFIT_USD),
        max_executions_per_block=cfg.get("MAX_EXECUTIONS", 3),
        streaming_multiplier=cfg.get("STREAMING_MULTIPLIER", 2.0),
        queue_size=cfg.get("QUEUE_SIZE", 10),
        async_workers=cfg.get("ASYNC_WORKERS", 1),
    )
