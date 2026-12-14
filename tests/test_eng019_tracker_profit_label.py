"""DSS-WO-ENG-019-R2 §B/§C — tracker profit labels from ACTUAL economics
evidence + historical-peak CLOSED display (offline, focused).

Numeric USD display is reserved for candidates whose canonical economics are
RESOLVED (``economics_status == "resolved"`` — the only state the canonical
economics layer reaches after a successful calculation that also wrote the
calculated ``net_profit_usd``). Everything else gets an honest non-numeric
label: ``quote-only`` (a quote returned, USD economics unresolved),
``unresolved`` (validation/simulation evidence without a returned quote), or
``unquoted`` (no trustworthy evidence at all — discovery-only candidates and
pre-check rejections). A ``rejected`` validation status alone is NOT
economics evidence. The CLOSED ``peak=`` display shows the HISTORICAL
maximum (``active.peak_profit_usd``) with its own recorded provenance label —
not the latest observation's profit. Tracker membership, fingerprints,
lifecycle records and numeric lifecycle fields are unchanged; this is a
display correction, not a lifecycle schema redesign.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from logger import Opportunity, OppLogger, OppType
from routing import ArbKind
from tracker import OpportunityTracker, _fingerprint, _profit_label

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
    return "\n".join(c.args[0] for c in log_mock.research.call_args_list)


def _closed_lines(log_mock) -> str:
    return "\n".join(c.args[0] for c in log_mock.info.call_args_list)


def _opened(opp, block=101) -> str:
    t = _tracker()
    with patch("tracker.log") as log_mock:
        t.process_block(block, [opp], filled_pools={})
    return _opened_line(log_mock)


# ── §B: economics-evidence labels ────────────────────────────────────────────

def test_1_unquoted_discovery_candidate_is_not_logged_as_calculated_zero():
    """A discovery-only CROSS_PROTOCOL candidate with spread metadata but no
    quote/economics must NOT be logged as a calculated ``$0.0000`` profit —
    it is logged as unquoted, with its spread and validation status."""
    line = _opened(_cross_candidate())
    assert "OPENED [CROSS_PROTOCOL]" in line
    assert "profit=unquoted" in line
    assert "$0.0000" not in line                       # not a calculated zero
    assert "spread=0.420%" in line                     # discovery context only
    assert "status=discovered" in line                 # validation status
    assert "hops=2" in line and "block=101" in line


def test_2_pre_check_rejection_without_validation_is_unquoted():
    """A ``rejected`` candidate with validation_performed=False and
    quote_returned=False (pre-check rejection: validation was NEVER
    performed, no quote obtained) must NOT be displayed as ``$0.0000``."""
    line = _opened(_cross_candidate(metadata={
        "validation_status": "rejected",
        "validation_performed": False,
        "quote_attempted": False,
        "quote_returned": False,
        "execution_simulated": False,
    }))
    assert "profit=unquoted" in line
    assert "$0.0000" not in line
    assert "status=rejected" in line


def test_3_quote_attempted_but_not_returned_is_unresolved():
    """Validation ran but the quote did not return: no quote evidence →
    still no calculated USD claim."""
    line = _opened(_cross_candidate(metadata={
        "validation_status": "rejected",
        "validation_performed": True,     # quote_attempted
        "quote_attempted": True,
        "quote_returned": False,
        "execution_simulated": False,
    }))
    assert "profit=unresolved" in line
    assert "$0.0000" not in line
    assert "profit=quote-only" not in line             # no quote actually returned


def test_4_quote_returned_but_economics_unresolved_is_quote_only():
    """A candidate that has a quote but no resolved USD economics must not be
    misrepresented as having a calculated USD profit."""
    line = _opened(_cross_candidate(
        net_profit_usd=0.0,
        metadata={
            "validation_status": "quote_validated",
            "validation_performed": True,
            "quote_returned": True,
            "quote_profit_wei": 12345,
            "economics_status": "unresolved",
            "economics_unresolved_reason": "native price unavailable",
        },
    ))
    assert "profit=quote-only" in line
    assert "$0.0000" not in line
    assert "profit=unquoted" not in line


def test_5_simulation_without_resolved_economics_is_not_calculated_zero():
    """execution_simulated=True but economics_status='unresolved' must NOT be
    displayed as a calculated ``$0.0000``."""
    line = _opened(_cross_candidate(metadata={
        "validation_status": "execution_simulated",
        "validation_performed": True,
        "quote_returned": True,
        "execution_simulated": True,
        "economics_status": "unresolved",
    }))
    assert "$0.0000" not in line
    assert "profit=quote-only" in line                 # quote evidence exists


def test_6_resolved_economics_display_the_actual_numeric_value():
    """economics_status='resolved' — the canonical economics layer's ONLY
    calculated state — displays the actual numeric USD: positive, a genuine
    calculated zero, and negative (the existing economics boundary allows
    net < 0; economics_profitable simply goes False)."""
    # resolved positive
    line = _opened(_cross_candidate(
        net_profit_usd=12.5,
        metadata={"validation_status": "quote_validated",
                  "economics_status": "resolved"},
    ))
    assert "profit=$12.5000" in line
    assert "status=quote_validated" in line
    # resolved genuine zero
    line2 = _opened(_cross_candidate(
        net_profit_usd=0.0,
        metadata={"economics_status": "resolved"},
    ))
    assert "profit=$0.0000" in line2
    assert "profit=unquoted" not in line2 and "quote-only" not in line2
    # resolved negative
    line3 = _opened(_cross_candidate(
        net_profit_usd=-1.25,
        metadata={"economics_status": "resolved",
                  "economics_profitable": False},
    ))
    assert "profit=$-1.2500" in line3


def test_7_label_helper_hierarchy():
    """Direct evidence-hierarchy checks on the label helper."""
    m = lambda **kw: {"economics_status": "unresolved", **kw}
    assert _profit_label(_cross_candidate(net_profit_usd=3.2,
        metadata={"economics_status": "resolved"})) == "$3.2000"
    assert _profit_label(_cross_candidate(metadata=m(quote_returned=True))) == "quote-only"
    assert _profit_label(_cross_candidate(
        metadata=m(quote_returned=False, execution_simulated=True))) == "unresolved"
    assert _profit_label(_cross_candidate(
        metadata=m(quote_returned=False, validation_performed=True))) == "unresolved"
    assert _profit_label(_cross_candidate(metadata=m())) == "unquoted"
    assert _profit_label(_cross_candidate(metadata={
        "validation_status": "rejected"})) == "unquoted"


# ── §C: CLOSED peak shows the historical maximum ─────────────────────────────

def test_8_closed_peak_reports_the_historical_maximum_not_the_latest():
    """Resolved $12.50 observed, then a later resolved $5.00: the CLOSED log
    reports peak=$12.5000 (the historical maximum), NOT the latest
    observation's $5.0000."""
    t = _tracker()
    fp = None
    events = []
    with patch("tracker.log") as log_mock, \
         patch.object(t, "_write_lifecycle", side_effect=events.append):
        t.process_block(101, [_cross_candidate(
            net_profit_usd=12.5,
            metadata={"economics_status": "resolved"})], filled_pools={})
        fp = next(iter(t._active))
        assert t._active[fp].peak_profit_usd == 12.5
        assert t._active[fp].peak_profit_label == "$12.5000"
        assert t._active[fp].peak_resolved is True

        t.process_block(102, [_cross_candidate(
            net_profit_usd=5.0,
            metadata={"economics_status": "resolved"})], filled_pools={})
        # the peak did NOT move down with the latest observation
        assert t._active[fp].peak_profit_usd == 12.5
        assert t._active[fp].peak_profit_label == "$12.5000"

        t.process_block(103, [], filled_pools={P1: "0x" + "ff" * 32})
    closed = _closed_lines(log_mock)
    assert "peak=$12.5000" in closed
    assert "$5.0000" not in closed                     # R1 regression: latest ≠ peak
    close_evt = events[-1]
    assert close_evt.status == "CLOSED"
    assert close_evt.peak_profit_usd == 12.5           # numeric lifecycle peak field


def test_9_peak_provenance_follows_the_observation_that_sets_the_peak():
    """An unquoted discovery candidate that later resolves positively: the
    peak provenance upgrades with the observation that SET the new maximum,
    and the CLOSED log reports the resolved peak."""
    t = _tracker()
    events = []
    with patch("tracker.log") as log_mock, \
         patch.object(t, "_write_lifecycle", side_effect=events.append):
        t.process_block(101, [_cross_candidate()], filled_pools={})
        fp = next(iter(t._active))
        assert t._active[fp].peak_profit_label == "unquoted"

        t.process_block(102, [_cross_candidate(
            net_profit_usd=12.5,
            metadata={"economics_status": "resolved"})], filled_pools={})
        assert t._active[fp].peak_profit_usd == 12.5
        assert t._active[fp].peak_profit_label == "$12.5000"

        # close via competitor fill
        t.process_block(103, [], filled_pools={P1: "0x" + "ff" * 32})
        assert fp not in t._active
        closed = _closed_lines(log_mock)
        assert "peak=$12.5000" in closed

    close_evt = events[-1]
    assert close_evt.status == "CLOSED"
    assert close_evt.peak_profit_usd == 12.5           # numeric, unchanged schema


def test_10_non_ready_candidates_stay_trackable_with_lifecycle_intact():
    """Preserved lifecycle: an unquoted (non-ready) candidate is tracked in
    the active map under the existing fingerprint semantics, its lifecycle
    OPEN event keeps the numeric USD fields (data compatibility — no new
    schema), and a later CLOSE still produces full lifecycle evidence with
    the unquoted peak label."""
    t = _tracker()
    events = []
    opp = _cross_candidate()
    fp = _fingerprint(opp)
    with patch("tracker.log") as log_mock, \
         patch.object(t, "_write_lifecycle", side_effect=events.append):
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

        closed = _closed_lines(log_mock)
        assert "peak=unquoted" in closed                # unquoted peak label
        assert "peak=$0.0000" not in closed

    close_evt = events[-1]
    assert close_evt.status == "CLOSED"
    assert close_evt.fingerprint == fp
    assert close_evt.peak_profit_usd == 0.0            # numeric, unchanged schema
    meta = t.last_close_metadata
    assert meta["outcome"] == "FILLED_BY_COMPETITOR"
    assert meta["overlap_matched_pool"] == P1


# ── R3 §A/§B: evidence-aware peak selection ──────────────────────────────────

def test_11_r3_unquoted_placeholder_then_resolved_negative_establishes_peak():
    """R3 §A.2: an unquoted default 0.0 at opening is a PLACEHOLDER, not an
    economic observation. The first resolved observation (-1.25, a NEGATIVE
    value) must establish the numeric peak, superseding the placeholder —
    the R2 value-only comparison would have kept 0.0."""
    t = _tracker()
    events = []
    with patch("tracker.log") as log_mock, \
         patch.object(t, "_write_lifecycle", side_effect=events.append):
        t.process_block(101, [_cross_candidate()], filled_pools={})
        fp = next(iter(t._active))
        assert t._active[fp].peak_resolved is False
        assert t._active[fp].peak_profit_label == "unquoted"

        t.process_block(102, [_cross_candidate(
            net_profit_usd=-1.25,
            metadata={"economics_status": "resolved",
                      "economics_profitable": False})], filled_pools={})
        assert t._active[fp].peak_resolved is True
        assert t._active[fp].peak_profit_usd == -1.25
        assert t._active[fp].peak_profit_label == "$-1.2500"

        t.process_block(103, [], filled_pools={P1: "0x" + "ff" * 32})
        assert fp not in t._active
        closed = _closed_lines(log_mock)
        assert "peak=$-1.2500" in closed
        assert "peak=unquoted" not in closed

    close_evt = events[-1]
    assert close_evt.status == "CLOSED"
    assert close_evt.peak_profit_usd == -1.25          # numeric lifecycle peak field


def test_12_r3_resolved_negative_peak_not_displaced_by_unquoted_placeholder():
    """R3 §A.4: a resolved -1.25 peak at opening must survive a later
    unquoted observation whose PLACEHOLDER default 0.0 compares greater."""
    t = _tracker()
    events = []
    with patch("tracker.log") as log_mock, \
         patch.object(t, "_write_lifecycle", side_effect=events.append):
        t.process_block(101, [_cross_candidate(
            net_profit_usd=-1.25,
            metadata={"economics_status": "resolved",
                      "economics_profitable": False})], filled_pools={})
        fp = next(iter(t._active))
        assert t._active[fp].peak_profit_usd == -1.25
        assert t._active[fp].peak_resolved is True

        # unquoted default 0.0 — placeholder > resolved peak; must NOT replace
        t.process_block(102, [_cross_candidate()], filled_pools={})
        assert t._active[fp].peak_profit_usd == -1.25
        assert t._active[fp].peak_profit_label == "$-1.2500"
        assert t._active[fp].peak_resolved is True

        t.process_block(103, [], filled_pools={P1: "0x" + "ff" * 32})
        assert fp not in t._active
        closed = _closed_lines(log_mock)
        assert "peak=$-1.2500" in closed
        assert "peak=unquoted" not in closed

    close_evt = events[-1]
    assert close_evt.status == "CLOSED"
    assert close_evt.peak_profit_usd == -1.25          # numeric lifecycle peak field


def test_13_r3_unquoted_placeholder_then_genuine_resolved_zero():
    """R3 §A.2: a genuine resolved 0.0 establishes the numeric peak over the
    unquoted placeholder — a calculated zero is a real observation."""
    t = _tracker()
    events = []
    with patch("tracker.log") as log_mock, \
         patch.object(t, "_write_lifecycle", side_effect=events.append):
        t.process_block(101, [_cross_candidate()], filled_pools={})
        fp = next(iter(t._active))
        assert t._active[fp].peak_resolved is False

        t.process_block(102, [_cross_candidate(
            net_profit_usd=0.0,
            metadata={"economics_status": "resolved"})], filled_pools={})
        assert t._active[fp].peak_resolved is True
        assert t._active[fp].peak_profit_usd == 0.0
        assert t._active[fp].peak_profit_label == "$0.0000"

        t.process_block(103, [], filled_pools={P1: "0x" + "ff" * 32})
        assert fp not in t._active
        closed = _closed_lines(log_mock)
        assert "peak=$0.0000" in closed
        assert "peak=unquoted" not in closed

    close_evt = events[-1]
    assert close_evt.status == "CLOSED"
    assert close_evt.peak_profit_usd == 0.0            # numeric lifecycle peak field


def test_14_r3_no_resolved_economics_throughout_lifetime_stays_nonnumeric():
    """R3 §A.5: with no resolved economics during the whole lifetime
    (unquoted open, quote-only later), CLOSED retains a NONNUMERIC peak
    label and the numeric lifecycle field keeps the placeholder — no
    numeric USD peak is claimed."""
    t = _tracker()
    events = []
    with patch("tracker.log") as log_mock, \
         patch.object(t, "_write_lifecycle", side_effect=events.append):
        t.process_block(101, [_cross_candidate()], filled_pools={})
        fp = next(iter(t._active))
        assert t._active[fp].peak_resolved is False

        # quote-only observation: a quote exists, USD economics unresolved —
        # still not a numeric peak candidate
        t.process_block(102, [_cross_candidate(metadata={
            "validation_status": "quote_validated",
            "validation_performed": True,
            "quote_returned": True,
            "economics_status": "unresolved",
        })], filled_pools={})
        assert t._active[fp].peak_resolved is False
        assert t._active[fp].peak_profit_label == "unquoted"

        t.process_block(103, [], filled_pools={P1: "0x" + "ff" * 32})
        assert fp not in t._active
        closed = _closed_lines(log_mock)
        assert "peak=unquoted" in closed
        assert "$0.0000" not in closed
        assert "peak=$" not in closed

    close_evt = events[-1]
    assert close_evt.status == "CLOSED"
    assert close_evt.peak_profit_usd == 0.0            # placeholder, schema unchanged
