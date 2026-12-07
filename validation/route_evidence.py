"""Route-fee and protocol evidence normalization (DSS-WO-ENG-018-R1 §R1-B).

The route fee data must be normalized ONCE, at the point the candidate is
created, into the representation Exec.sol expects:

  * ``fees_bps`` — per-pool fee in basis points (the graph/PendingOpportunity
    unit);
  * ``fees_pip`` — per-pool fee in pips (uint24 fee-tier units, bps × 100),
    the array passed inside ArbData to yieldOut()/swap().

Both `OpportunityValidator` and `AdversarialSimulator` consume the SAME
normalized metadata array through this module — never their own re-derivation
— so validation, adversarial simulation and construction all describe the
same ordered fee array. Evidence is never invented: a route whose per-pool
fee or protocol evidence is missing/invalid cannot become execution-ready
(fail closed), and no empty fee array is ever defaulted for a route with
pools.
"""
from __future__ import annotations

from typing import Iterable


def _coerce_pip_list(raw: Iterable, pools_len: int) -> list[int] | None:
    """Coerce a fee iterable to a validated pip array, or None when the
    evidence is missing/invalid for the route's pool count."""
    if raw is None:
        return None
    try:
        pips = [int(f) for f in raw]
    except (TypeError, ValueError):
        return None
    if len(pips) != pools_len or pools_len == 0:
        return None
    if any(p <= 0 for p in pips):
        return None
    return pips


def route_fees_pip(opp) -> "list[int] | None":
    """The normalized per-pool fee array (pips) for a candidate, or None.

    Source-of-truth precedence (normalized ONCE at candidate creation):
      1. ``metadata["fees_pip"]`` — already in Exec.sol units;
      2. ``metadata["fees_bps"]`` — basis points, × 100;
      3. ``opp.fees`` — the raw graph/cycle fee list (basis points).
    Any source whose length does not match the route's pool count, or that
    contains non-positive/non-numeric entries, yields None (fail closed —
    the caller must reject the candidate, never invent fees or default to an
    empty array).
    """
    meta = opp.metadata or {}
    pools_len = len(getattr(opp, "pools", []) or [])
    if pools_len == 0:
        return None
    if meta.get("fees_pip") is not None:
        return _coerce_pip_list(meta.get("fees_pip"), pools_len)
    if meta.get("fees_bps") is not None:
        pips = _coerce_pip_list(meta.get("fees_bps"), pools_len)
        return None if pips is None else [p * 100 for p in pips]
    fees = getattr(opp, "fees", None)
    if fees:
        pips = _coerce_pip_list(fees, pools_len)
        return None if pips is None else [p * 100 for p in pips]
    return None


def route_fee_evidence_status(opp) -> str:
    """'ok' | 'missing' | 'invalid' — explicit fee-evidence status.

    'missing'  — no fee evidence at all for a route with pools;
    'invalid'  — evidence present but wrong length / non-positive /
                 non-numeric (never silently corrected);
    'ok'       — a validated pip array of exactly pool-count entries.
    """
    meta = opp.metadata or {}
    pools_len = len(getattr(opp, "pools", []) or [])
    if pools_len == 0:
        return "missing"
    present = (meta.get("fees_pip") is not None or meta.get("fees_bps") is not None
               or bool(getattr(opp, "fees", None)))
    if not present:
        return "missing"
    return "ok" if route_fees_pip(opp) is not None else "invalid"


def route_protocol_evidence(opp) -> "list[str] | None":
    """Per-pool protocol evidence for the route, or None when absent.

    Precedence: ``metadata["protocols"]`` (mempool candidates carry it from
    PendingOpportunity.to_opportunity) then ``metadata["versions"]``
    (detector cycles). A list shorter than the pool count is incomplete
    evidence → None (the V2-fee check then fails closed instead of guessing).
    """
    meta = opp.metadata or {}
    pools_len = len(getattr(opp, "pools", []) or [])
    for key in ("protocols", "versions"):
        raw = meta.get(key)
        if raw:
            try:
                entries = [str(getattr(e, "value", e) or "") for e in raw]
            except TypeError:
                return None
            if len(entries) >= pools_len and pools_len > 0:
                return entries
    return None
