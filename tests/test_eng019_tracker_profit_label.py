"""DSS-WO-ENG-019 §B — tracker profit-label distinction (offline, focused).

The tracker log must distinguish an UNQUOTED profit (no trustworthy
quote/economics exists — the zero is the Opportunity dataclass default, as
with CrossProtocolDetector spread candidates that carry
``estimated_profit_usd=0.0`` and no exact trade-size quote at discovery)
from an actual CALCULATED zero. Non-ready candidates stay trackable with
their lifecycle behavior intact: numeric lifecycle fields, fingerprints and
deduplication are unchanged — only the human log line changes.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from logger import Opportunity, OppLogger, OppType
from routing import ArbKind
from tracker import OpportunityTracker, _fingerprint

USDC = "0x" + "a0" * 20
WETH = "0x" + "b0" * 20
P1 = "0x" + "c0" * 20
P2 = "0x" + "d0" * 20


def _cross_candidate(**kw) -> Opportunity:
    """Discovery-only CROSS_PROTOCOL candidate, exactly as the detector
    emits it: spread-derived ratio, estimated_profit_usd=0.0, no quote and
    no economics (net_profit_usd stays the dataclass default 0.0)."""
    return Opportunity(
        opp_type=OppType.CROSS_PROTOCOL,
        chain_id=1,
        block_number=101,
        arb_kind=ArbKind.LIQUIDITY_FRAGMENTATION,
        tokens=[USDC, WETH, USDC],
        pools=[P1, P2],
        dexes=["uniswap_v3", "curve"],
        estimated_profit_ratio=0.0042,
        estimated_profit_usd=0.0,
        confidence=0.65,
        metadata={
            "arb_kind": "liquidity_fragmentation",
            "spread_pct": 0.42,
            "detector": "CrossProtocolDetector",
            **kw.pop("metadata", {}),
        },
        **kw,
    )


def _tracker() -> OpportunityTracker:
    return OpportunityTracker(OppLogger(log_dir=tempfile.mkdtemp()))


def _opened_line(log_mock) -> str:
    calls = [c.args[0] for c in log_mock.research.call_args_list]
    return "\n".join(calls)


def test_1_unquoted_discovery_candidate_is_not_logged_as_calculated_zero():
    """A discovery-only CROSS_PROTOCOL candidate with spread metadata but no
    quote/economics must NOT be logged as a calculated ``$0.0000`` profit —
    it is logged as unquoted, with its spread and validation status."""
    t = _tracker()
    opp = _cross_candidate()
    with patch("tracker.log") as log_mock:
        t.process_block(101, [opp], filled_pools={})
    line = _opened_line(log_mock)
    assert "OPENED [CROSS_PROTOCOL]" in line
    assert "profit=unquoted" in line
    assert "$0.0000" not in line                       # not a calculated zero
    assert "spread=0.420%" in line                     # discovery context
    assert "status=discovered" in line                 # validation status
    assert "hops=2" in line and "block=101" in line


def test_2_established_economics_keep_the_numeric_usd_value():
    """Where actual profit economics have been calculated, the numeric USD
    display is retained — including a genuine CALCULATED zero (a candidate
    that went through economics and evaluated to zero is shown as $0.0000,
    distinct from an unquoted one)."""
    t = _tracker()
    opp = _cross_candidate(
        net_profit_usd=12.5,
        metadata={"validation_status": "quote_validated"},
    )
    with patch("tracker.log") as log_mock:
        t.process_block(101, [opp], filled_pools={})
    line = _opened_line(log_mock)
    assert "profit=$12.5000" in line
    assert "status=quote_validated" in line
    assert "profit=unquoted" not in line

    # a calculated zero stays numeric: economics existed, the number is zero
    t2 = _tracker()
    zero = _cross_candidate(net_profit_usd=0.0,
                            metadata={"validation_status": "quote_validated"})
    with patch("tracker.log") as log_mock2:
        t2.process_block(101, [zero], filled_pools={})
    line2 = _opened_line(log_mock2)
    assert "profit=$0.0000" in line2
    assert "profit=unquoted" not in line2

    # a rejected candidate also went through actual economics → numeric
    t3 = _tracker()
    rejected = _cross_candidate(metadata={"validation_status": "rejected"})
    with patch("tracker.log") as log_mock3:
        t3.process_block(101, [rejected], filled_pools={})
    assert "profit=$0.0000" in _opened_line(log_mock3)


def test_3_non_ready_candidates_stay_trackable_with_lifecycle_intact():
    """Preserved lifecycle: an unquoted (non-ready) candidate is tracked in
    the active map under the existing fingerprint semantics, its lifecycle
    OPEN event keeps the numeric USD fields (data compatibility — no new
    schema), and a later CLOSE still produces full lifecycle evidence."""
    t = _tracker()
    events = []
    opp = _cross_candidate()
    fp = _fingerprint(opp)
    with patch("tracker.log"), patch.object(t, "_write_lifecycle", side_effect=events.append):
        t.process_block(101, [opp], filled_pools={})

        # tracked, non-ready, numeric lifecycle fields preserved
        assert fp in t._active
        active = t._active[fp]
        assert active.peak_profit_usd == 0.0
        assert active.opp.net_profit_usd == 0.0
        assert active.opp.metadata["spread_pct"] == 0.42

        open_evt = events[-1]
        assert open_evt.status == "OPEN"
        assert open_evt.open_profit_usd == 0.0
        assert open_evt.peak_profit_usd == 0.0
        assert open_evt.fingerprint == fp

        # a competitor fills one of the route pools → normal lifecycle CLOSE
        t.process_block(102, [], filled_pools={P1: "0x" + "ff" * 32})
        assert fp not in t._active

    close_evt = events[-1]
    assert close_evt.status == "CLOSED"
    assert close_evt.fingerprint == fp
    assert close_evt.peak_profit_usd == 0.0            # numeric, unchanged schema
    meta = t.last_close_metadata
    assert meta["outcome"] == "FILLED_BY_COMPETITOR"
    assert meta["overlap_matched_pool"] == P1
