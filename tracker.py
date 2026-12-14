"""
Enhanced Tracker Module
==================
Opportunity lifetime tracking with fingerprinting.
"""
from __future__ import annotations

import hashlib
import os
import time
import threading
from dataclasses import dataclass, field
from typing import Optional

from log import get_logger
from logger import Opportunity, OppLogger, OppType
from executor.executor import ExecutionResult

log = get_logger("tracker")


# ════════════════════════════════════════════════════════════════════════════════
# LIFECYCLE EVENTS
# ════════════════════════════════════════════════════════════════════════════════

@dataclass
class LifecycleEvent:
    """Lifecycle event for an opportunity."""
    fingerprint: str
    status: str  # "OPEN", "CLOSED"
    opp_type: str
    chain_id: int
    
    open_block: int
    open_time: float
    close_block: Optional[int] = None
    close_time: Optional[float] = None
    last_seen_block: int = 0
    duration_blocks: int = 0
    duration_seconds: float = 0.0
    
    peak_profit_usd: float = 0.0
    open_profit_usd: float = 0.0
    close_profit_usd: float = 0.0
    update_count: int = 0
    
    tokens: list = field(default_factory=list)
    pools: list = field(default_factory=list)
    dexes: list = field(default_factory=list)
    arb_kind: str = "cycle"
    metadata: dict = field(default_factory=dict)
    
    def to_dict(self) -> dict:
        return {
            "fingerprint": self.fingerprint,
            "status": self.status,
            "opp_type": self.opp_type,
            "arb_kind": self.arb_kind,
            "chain_id": self.chain_id,
            "open_block": self.open_block,
            "open_time": self.open_time,
            "close_block": self.close_block,
            "close_time": self.close_time,
            "last_seen_block": self.last_seen_block,
            "duration_blocks": self.duration_blocks,
            "duration_seconds": round(self.duration_seconds, 3),
            "peak_profit_usd": round(self.peak_profit_usd, 6),
            "open_profit_usd": round(self.open_profit_usd, 6),
            "close_profit_usd": round(self.close_profit_usd, 6),
            "update_count": self.update_count,
            "tokens": self.tokens,
            "pools": self.pools,
            "dexes": self.dexes,
            "metadata": self.metadata,
        }


# ════════════════════════════════════════════════════════════════════════════════
# ACTIVE OPPORTUNITY STATE
# ════════════════════════════════════════════════════════════════════════════════

@dataclass
class _ActiveOpp:
    """In-memory state for an active opportunity."""
    fingerprint: str
    opp: Opportunity
    open_block: int
    open_time: float
    last_seen_block: int
    last_seen_time: float
    peak_profit_usd: float
    update_count: int = 0
    # DSS-WO-ENG-019-R2 §C + R3 §A: minimal provenance for the CLOSED ``peak=``
    # display — the profit label of the observation that SET the peak value
    # (the historical maximum), refreshed only when the peak value is
    # replaced. ``peak_resolved`` records whether that value came from a
    # RESOLVED canonical-economics observation: only resolved observations
    # qualify as numeric USD peaks; the default ``0.0`` on an unquoted or
    # unresolved candidate is a placeholder, never a genuine economic
    # observation. ``active.opp`` is the LATEST observation and is NOT
    # interchangeable with the peak. No profit-history subsystem.
    peak_profit_label: str = "unquoted"
    peak_resolved: bool = False


# ════════════════════════════════════════════════════════════════════════════════
# TRACKER
# ════════════════════════════════════════════════════════════════════════════════

class OpportunityTracker:
    """
    Tracks opportunity lifetimes across blocks.
    - Deduplicates opportunities by fingerprint
    - Logs OPENED/CLOSED events
    - Tracks lifetime statistics
    """
    
    def __init__(self, logger: OppLogger):
        self._logger = logger
        self._active: dict[str, _ActiveOpp] = {}
        self._lock = threading.RLock()
        log.info("OpportunityTracker initialised")
        self._lifetime_stats: dict[str, _LifetimeStats] = {}
    
    def process_block(
        self,
        block_number: int,
        detected: list[Opportunity],
        filled_pools: dict[str, str] = None,
        *,
        detector_scheduled: set | None = None,
        searched_pools: set | None = None,
    ) -> None:
        """Process detected opportunities for a block.

        DSS-WO-MI-105 WS-D + R1: detector schedules are thesis-dependent, and a
        detector invocation does not by itself prove that a particular
        candidate's route was searched. ``detector_scheduled`` is the set of
        detector names whose ``on_block()`` actually ran in this block (from
        ``PipelineResult.scheduled_detectors``); ``searched_pools`` is the
        invocation's ACTUAL search scope (from ``PipelineResult.searched_pools``
        — reactive touched pools plus the scheduled slice's seed pools).

        A non-filled candidate is expired as detector-observed absence ONLY
        when (a) its origin detector ran in this block AND (b) every route pool
        was within that invocation's search scope — absence then means the
        route was genuinely searched and not found. Otherwise the candidate is
        retained until the bounded hard-TTL (``TRACKER_HARD_TTL_BLOCKS``,
        default 64 — above every detector's ``block_interval`` and the
        scheduled-pass interval) ages it out as a TIMEOUT — recorded with a
        ``tracker_closure_basis`` that distinguishes a hard-TTL timeout from an
        observed disappearance (a timeout is never labeled as proof that the
        opportunity disappeared). Mempool-origin candidates are exempt from the
        scope requirement (their trigger transaction is gone with the block, so
        absence is meaningful). Callers that pass neither set keep the legacy
        unconditional-TTL behaviour. No CLOSE is ever fabricated; the outcome
        basis stays the honest tracker absence/TTL heuristic."""
        with self._lock:
            now = time.time()
            filled_pools = filled_pools or {}
            
            # Build fingerprint map for this block
            this_block: dict[str, Opportunity] = {}
            for opp in detected:
                fp = _fingerprint(opp)
                if fp not in this_block or opp.net_profit_usd > this_block[fp].net_profit_usd:
                    this_block[fp] = opp
            
            # Handle NEW (OPENED) opportunities
            for fp, opp in this_block.items():
                if fp not in self._active:
                    active = _ActiveOpp(
                        fingerprint=fp,
                        opp=opp,
                        open_block=block_number,
                        open_time=now,
                        last_seen_block=block_number,
                        last_seen_time=now,
                        peak_profit_usd=opp.net_profit_usd,
                        peak_profit_label=_profit_label(opp),
                        peak_resolved=_economics_resolved(opp),
                    )
                    self._active[fp] = active
    
                    opp_type_str = opp.opp_type.value if hasattr(opp.opp_type, "value") else str(opp.opp_type)
                    # DSS-WO-ENG-019-R2 §B: the profit label comes from
                    # ACTUAL economics evidence (numeric only when the
                    # canonical economics are resolved), with the discovery
                    # context (spread + validation stage) alongside.
                    profit_disp, stage_str = _profit_display(opp)
                    spread_part = _spread_part(opp)
                    log.research(
                        f"OPENED [{opp_type_str}] fp={fp} "
                        f"profit={profit_disp}"
                        f"{spread_part} status={stage_str} "
                        f"hops={len(opp.pools)} dexes={opp.dexes} "
                        f"block={block_number}"
                    )
    
                    # Log the opportunity
                    self._logger.log(opp)
    
                    # Write lifecycle event
                    self._write_lifecycle(LifecycleEvent(
                        fingerprint=fp,
                        status="OPEN",
                        opp_type=opp_type_str,
                        chain_id=opp.chain_id,
                        arb_kind=getattr(opp.arb_kind, "value", str(opp.arb_kind)),
                        open_block=block_number,
                        open_time=now,
                        last_seen_block=block_number,
                        open_profit_usd=opp.net_profit_usd,
                        peak_profit_usd=opp.net_profit_usd,
                        tokens=opp.tokens,
                        pools=opp.pools,
                        dexes=opp.dexes,
                        metadata=opp.metadata,
                    ))
            
            # Update EXISTING opportunities
            for fp, active in self._active.items():
                if fp in this_block:
                    opp = this_block[fp]
                    active.last_seen_block = block_number
                    active.last_seen_time = now
                    active.update_count += 1
                    # DSS-WO-ENG-019-R3 §A: evidence-aware peak selection —
                    # only an observation whose canonical economics are
                    # RESOLVED qualifies as a numeric USD peak candidate; the
                    # dataclass-default 0.0 on an unquoted/quote-only/
                    # unresolved candidate is a placeholder, never a genuine
                    # economic observation. The first resolved observation
                    # establishes the numeric peak (including a zero or
                    # negative value, superseding any placeholder); once a
                    # resolved peak exists, only a strictly greater RESOLVED
                    # net profit may replace it. Non-resolved observations
                    # never displace an established resolved peak merely
                    # because their placeholder value compares greater.
                    if _economics_resolved(opp):
                        if not active.peak_resolved:
                            active.peak_profit_usd = opp.net_profit_usd
                            active.peak_profit_label = _profit_label(opp)
                            active.peak_resolved = True
                        elif opp.net_profit_usd > active.peak_profit_usd:
                            active.peak_profit_usd = opp.net_profit_usd
                            active.peak_profit_label = _profit_label(opp)
                    active.opp = opp
            
            # Handle CLOSED (disappeared) or STALE (TTL expired) opportunities
            MAX_STALE_BLOCKS = 5  # evict if not re-detected within 5 blocks
            # MI-105 WS-D: bounded hard-TTL for candidates whose detector was
            # NOT scheduled in the absent blocks — eventual (honest) closure
            # without fabricating disappearance evidence per block. Must stay
            # above every detector cadence and the scheduled-pass interval.
            try:
                hard_ttl = max(MAX_STALE_BLOCKS, int(os.getenv("TRACKER_HARD_TTL_BLOCKS", "64") or 64))
            except Exception:
                hard_ttl = 64

            for fp, active in list(self._active.items()):
                if fp in this_block:
                    continue

                opp = active.opp

                # Check if this opportunity was likely 'filled' by a competitor
                matched_pool = next((p.lower() for p in opp.pools if p.lower() in filled_pools), None)
                is_filled = matched_pool is not None

                # MI-105 WS-D + R1: schedule-AWARE and SCOPE-AWARE expiry gate
                # (see process_block docstring). Absence is detector-observed
                # only when the origin detector ran AND the route was inside
                # the invocation's actual search scope.
                if detector_scheduled is None:
                    schedule_ok = True  # legacy callers: unconditional TTL
                    closure_basis = "tracker_legacy_ttl"
                else:
                    m = getattr(opp, "metadata", {}) or {}
                    is_mempool = bool(m.get("is_mempool"))
                    origin = str(m.get("detector", "") or "")
                    origin_ran = is_mempool or (origin in detector_scheduled)
                    scope_ok = False
                    if origin_ran:
                        if is_mempool:
                            scope_ok = True  # trigger tx gone with the block
                        elif searched_pools is not None and opp.pools:
                            route = {(p or "").lower() for p in opp.pools}
                            scope_ok = route.issubset({(p or "").lower() for p in searched_pools})
                    schedule_ok = scope_ok
                    closure_basis = ("detector_scope_absence" if schedule_ok
                                     else "tracker_hard_ttl_timeout")
                ttl_blocks = MAX_STALE_BLOCKS if schedule_ok else hard_ttl

                # Not filled and not stale yet - keep tracking
                if not is_filled and (block_number - active.last_seen_block) <= ttl_blocks:
                    continue
                
                # Actually closing this opp - remove from active
                self._active.pop(fp)
                
                opp_type_str = (
                    opp.opp_type.value if hasattr(opp.opp_type, "value") else str(opp.opp_type)
                )
                duration_blocks = active.last_seen_block - active.open_block + 1
                duration_seconds = active.last_seen_time - active.open_time
                
                metadata = opp.metadata.copy()
                metadata["detector_scheduled_at_close"] = bool(schedule_ok)
                # MI-105-R1 WS-D: a hard-TTL timeout must be distinguishable
                # from an observed disappearance — never label an unobserved
                # timeout as proof the opportunity disappeared.
                metadata["tracker_closure_basis"] = (
                    "competitor_overlap" if is_filled else closure_basis)
                self.last_close_metadata = metadata
                if is_filled:
                    metadata["outcome"] = "FILLED_BY_COMPETITOR"
                    metadata["tx_hash"] = filled_pools[matched_pool]
                    # DSS-WO-MI-103 §6: preserve the overlap evidence itself —
                    # WHICH pool was touched by a mined transaction. The label
                    # remains an observed overlap heuristic, never proof of
                    # confirmed competitor capture.
                    metadata["overlap_matched_pool"] = matched_pool
                else:
                    metadata["outcome"] = "EXPIRED"
    
                outcome_label = "FILLED" if is_filled else "EXPIRED"
                # DSS-WO-ENG-019-R2 §C: the peak display shows the HISTORICAL
                # maximum (active.peak_profit_usd) with its own provenance
                # label — not the latest observation's profit
                # (active.opp.net_profit_usd), which R1 had mistakenly
                # substituted. The unquoted/resolved distinction is preserved
                # for that peak via the recorded label.
                log.info(
                    f"CLOSED [{opp_type_str}] fp={fp} outcome={outcome_label} "
                    f"lived={duration_blocks}blk/{duration_seconds:.1f}s "
                    f"peak={active.peak_profit_label}"
                )
    
                evt = LifecycleEvent(
                    fingerprint=fp,
                    status="CLOSED",
                    opp_type=opp_type_str,
                    arb_kind=getattr(opp.arb_kind, "value", str(opp.arb_kind)),
                    chain_id=opp.chain_id,
                    open_block=active.open_block,
                    open_time=active.open_time,
                    close_block=block_number,
                    close_time=now,
                    last_seen_block=active.last_seen_block,
                    duration_blocks=duration_blocks,
                    duration_seconds=duration_seconds,
                    peak_profit_usd=active.peak_profit_usd,
                    open_profit_usd=opp.net_profit_usd,
                    close_profit_usd=active.opp.net_profit_usd,
                    update_count=active.update_count,
                    tokens=opp.tokens,
                    pools=opp.pools,
                    dexes=opp.dexes,
                    metadata=metadata,
                )
                self._write_lifecycle(evt)
                self._update_lifetime_stats(evt)
    
    # ═══════════════════════════════════════════════════════════════════════════════
    # PUBLIC API
    # ════════════════════════════════════════════════════════════════════════════════
    
    def close_executed(self, opp: Opportunity, block_number: int, result: ExecutionResult, actual_profit_usd: float) -> None:
        """Close an opportunity with execution result data."""
        with self._lock:
            fp = _fingerprint(opp)
            if fp not in self._active:
                return
            
            active = self._active.pop(fp)
            now = time.time()
            
            opp_type_str = opp.opp_type.value if hasattr(opp.opp_type, "value") else str(opp.opp_type)
            duration_blocks = block_number - active.open_block
            duration_seconds = now - active.open_time
            
            log.info(
                f"CLOSED [{opp_type_str}] fp={fp} outcome=EXECUTED "
                f"lived={duration_blocks}blk/{duration_seconds:.1f}s "
                f"profit=${actual_profit_usd:.4f} tx={result.tx_hash[:16]}"
            )

            self._logger.log_execution(
                block_number, result.tx_hash, result.profit_wei, actual_profit_usd,
                result.gas_cost_usd, result.lender, result.method
            )
            
            evt = LifecycleEvent(
                fingerprint=fp,
                status="CLOSED",
                opp_type=opp_type_str,
                chain_id=opp.chain_id,
                arb_kind=getattr(opp.arb_kind, "value", str(opp.arb_kind)),
                open_block=active.open_block,
                open_time=active.open_time,
                close_block=block_number,
                close_time=now,
                last_seen_block=block_number,
                duration_blocks=duration_blocks,
                duration_seconds=duration_seconds,
                peak_profit_usd=actual_profit_usd,
                open_profit_usd=active.opp.net_profit_usd,
                close_profit_usd=actual_profit_usd,
                update_count=active.update_count,
                tokens=opp.tokens,
                pools=opp.pools,
                dexes=opp.dexes,
                metadata={"outcome": "EXECUTED", "tx_hash": result.tx_hash, "actual_profit_usd": actual_profit_usd},
            )
            self._write_lifecycle(evt)
            self._update_lifetime_stats(evt)
    
    @property
    def active(self) -> list[_ActiveOpp]:
        """Get active opportunities sorted by age."""
        return sorted(self._active.values(), key=lambda a: a.open_block)
    
    @property
    def active_count(self) -> int:
        return len(self._active)
    
    def lifetime_stats(self) -> list:
        return sorted(
            self._lifetime_stats.values(),
            key=lambda s: s.avg_duration_blocks,
            reverse=True,
        )
    
    # ═══════════════════════════════════════════════════════════════════════════════
    # INTERNAL
    # ═══════════════════════════════════════════════════════════════════════════════
    
    def _write_lifecycle(self, evt: LifecycleEvent) -> None:
        # DSS-WO-MI-103 §2/§3: terminal CLOSE events flow into the shadow
        # validation record through this ONE central lifecycle-write path
        # (both closure paths — process_block() and close_executed() —
        # converge here). Purely observational; failures never disturb the
        # tracker.
        if evt.status == "CLOSED":
            try:
                from shadow.recorder import get_recorder
                get_recorder().record_terminal(evt)
            except Exception:
                pass

        import json
        from pathlib import Path
        from config import LOG_DIR

        try:
            path = Path(LOG_DIR) / "lifecycle.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            
            # Read existing events, update if same fingerprint, else append
            events = {}
            if path.exists():
                with open(path, "r", encoding="utf-8") as f:
                    for line in f:
                        try:
                            data = json.loads(line)
                            fp = data.get("fingerprint")
                            if fp:
                                events[fp] = data
                        except:
                            continue
            
            # Update sequence
            events[evt.fingerprint] = evt.to_dict()
            
            # Rewrite file (consolidated)
            with open(path, "w", encoding="utf-8") as f:
                for ev_data in events.values():
                    f.write(json.dumps(ev_data) + "\n")
                f.flush()
                
        except Exception as e:
            log.warning(f"Failed to write lifecycle event {evt.fingerprint}: {e}")
    
    def _update_lifetime_stats(self, evt: LifecycleEvent) -> None:
        key = evt.opp_type
        if key not in self._lifetime_stats:
            self._lifetime_stats[key] = _LifetimeStats(opp_type=key)
        self._lifetime_stats[key].record(evt)


# ════════════════════════════════════════════════════════════════════════════════
# LIFETIME STATISTICS
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _LifetimeStats:
    """Lifetime statistics for a strategy type."""
    opp_type: str
    closed_count: int = 0
    total_duration_blocks: int = 0
    max_duration_blocks: int = 0
    min_duration_blocks: int = 999_999
    avg_duration_blocks: float = 0.0
    total_duration_secs: float = 0.0
    avg_duration_secs: float = 0.0
    max_duration_secs: float = 0.0
    avg_peak_profit_usd: float = 0.0
    total_peak_profit_usd: float = 0.0
    
    def record(self, evt: LifecycleEvent) -> None:
        self.closed_count += 1
        self.total_duration_blocks += evt.duration_blocks
        self.total_duration_secs += evt.duration_seconds
        self.total_peak_profit_usd += evt.peak_profit_usd
        self.max_duration_blocks = max(self.max_duration_blocks, evt.duration_blocks)
        self.min_duration_blocks = min(self.min_duration_blocks, evt.duration_blocks)
        self.max_duration_secs = max(self.max_duration_secs, evt.duration_seconds)
        self.avg_duration_blocks = self.total_duration_blocks / self.closed_count
        self.avg_duration_secs = self.total_duration_secs / self.closed_count
        self.avg_peak_profit_usd = self.total_peak_profit_usd / self.closed_count


# ═══════════════════════════════════════════════════════════════════════════════
# FINGERPRINTING
# ═══════════════════════════════════════════════════════════════════════════════

def _economics_resolved(opp: Opportunity) -> bool:
    """True when the canonical economics layer actually resolved this
    candidate's USD economics (DSS-WO-ENG-019-R3 §A): only such observations
    qualify as numeric USD peak candidates — the default ``net_profit_usd``
    on every other candidate is a dataclass placeholder, not an observation."""
    return bool((opp.metadata or {}).get("economics_status") == "resolved")


def _profit_label(opp: Opportunity) -> str:
    """The profit display label for a tracker log line, from ACTUAL
    economics evidence (DSS-WO-ENG-019-R2 §B).

    ``net_profit_usd`` defaults to zero on the Opportunity dataclass, so a
    zero is NOT evidence of a calculated profit. The evidence hierarchy,
    straight from the existing pipeline fields:

    * ``economics_status == "resolved"`` — set ONLY by the canonical
      economics layer on a successful calculation that also wrote the
      calculated USD ``net_profit_usd`` → the numeric display, including a
      genuine calculated ``$0.0000`` and negative values.
    * ``quote_returned`` — the validation layer recorded an actual returned
      quote, but the canonical USD economics were not resolved →
      ``quote-only`` (a quote exists; no calculated USD profit is claimed).
    * ``execution_simulated`` / ``validation_performed`` — validation or
      simulation evidence exists but no quote returned and economics are
      unresolved → ``unresolved``.
    * anything else (discovery-only candidates, pre-check rejections where
      ``validation_performed=False`` and no quote was obtained) →
      ``unquoted``.

    A ``rejected`` validation status alone is NOT economics evidence: a
    pre-check rejection never performed validation and never obtained a
    quote, so its default-zero profit is unquoted, never ``$0.0000``. No USD
    profit is ever derived from the spread alone. Display-only: lifecycle
    records keep the numeric ``net_profit_usd`` fields (existing schema)."""
    meta = opp.metadata or {}
    if meta.get("economics_status") == "resolved":
        return f"${opp.net_profit_usd:.4f}"
    if meta.get("quote_returned"):
        return "quote-only"
    if meta.get("execution_simulated") or meta.get("validation_performed"):
        return "unresolved"
    return "unquoted"


def _profit_display(opp: Opportunity) -> tuple[str, str]:
    """(profit label, validation status) pair for the OPENED log line — see
    ``_profit_label`` for the economics-evidence rules (R2 §B)."""
    stage = (opp.metadata or {}).get("validation_status")
    return _profit_label(opp), (str(stage) if stage else "unknown")


def _spread_part(opp: Opportunity) -> str:
    """`` spread=X.XXX%`` fragment when the candidate carries a spread in
    metadata (e.g. CrossProtocolDetector's ``spread_pct``) — discovery
    context only, never a USD-profit derivation."""
    spread = (opp.metadata or {}).get("spread_pct")
    if spread is None:
        return ""
    try:
        return f" spread={float(spread):.3f}%"
    except (TypeError, ValueError):
        return ""


def _fingerprint(opp: Opportunity) -> str:
    """
    Create the stable EXECUTABLE-ROUTE fingerprint for an opportunity
    (DSS-WO-ENG-017 §5): chain + ordered token path + ordered pool path +
    dex set — exactly OpportunityEngine._identity_key's components.

    The fingerprint deliberately EXCLUDES the detector thesis (arb_kind)
    and the semantic classification (opp_type): two otherwise identical
    executable routes discovered by different detectors (e.g. a CycleDetector
    two-pool cross-DEX cycle and a CrossProtocolDetector anchor-pair
    fragmentation on the same pools) are the SAME transaction candidate and
    must share one lifecycle record and one execution-queue slot, so a
    duplicate can never enter execution twice through different detector
    sources. Thesis/provenance distinction lives in the opportunity
    metadata (arb_kind, detector, detector_provenance) and in the lifecycle
    event records, which still capture the representative arb_kind/opp_type
    at open/close time.

    tokens[0] (the borrowed root token) and the ordered pool path are part
    of the identity: the same pools traversed from a different root token
    is a different borrow and a different transaction.
    """
    chain_id = getattr(opp, "chain_id", 0)
    tokens_key = "|".join(t.lower() for t in opp.tokens)
    pools_key = "|".join(p.lower() for p in opp.pools)
    dex_key = "|".join(sorted({d.lower() for d in opp.dexes}))
    raw = f"{chain_id}:{tokens_key}:{pools_key}:{dex_key}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]

