"""Provider-aware pending-transaction stream selection.

A node's mempool is local; no single public RPC gives a complete global view.
This module treats every stream as a partial observation and selects the
subscription METHOD from the EFFECTIVE websocket endpoint's provider — not
from the chain id alone (MI-106-R1 WS-A: the repository's default Ethereum
endpoint is ``config.get_ws_url(1)`` == ``wss://ethereum.drpc.org``, which
outranks the configured Alchemy endpoint by priority, so the previous
chain-id-only selection sent an Alchemy-specific method to a non-Alchemy
provider).

Provider decision table (sources recorded in the delivery report):

┌────────────────────┬─────────────────────────────┬──────────────────────────────────────────────┐
│ provider (by host) │ method                      │ filter / notes                               │
├────────────────────┼─────────────────────────────┼──────────────────────────────────────────────┤
│ alchemy, chains    │ alchemy_pendingTransactions │ {"toAddress": [≤1000], "hashesOnly": false}  │
│ 1/11155111/137     │                             │ documented: ETH mainnet, ETH Sepolia, Matic  │
│ alchemy, other     │ newPendingTransactions      │ filtered support NOT established → standard  │
│  chains            │                             │                                              │
│ drpc (diagnostics  │ newPendingTransactions      │ DSS-WO-ENG-019 §A: every non-Alchemy         │
│ only — provider    │                             │ endpoint uses the STANDARD hash-notification │
│ identification     │                             │ method; no dRPC-specific subscription exists │
│ never selects a    │                             │ (each notification carries a hash that is    │
│ method)            │                             │ retrieved via eth_getTransactionByHash and   │
│                    │                             │ narrowed by the watcher's existing local     │
│                    │                             │ target/stalked filtering and queue           │
│                    │                             │ accounting)                                  │
│ unknown            │ newPendingTransactions      │ deliberately selected standard method; NO    │
│                    │                             │ provider-specific method sent speculatively  │
│ explicit override  │ MEMPOOL_PENDING_SUBSCRIPTION│ HOST-BOUND (DSS-WO-ENG-019-R2 §A): an        │
│                    │                             │ override can never bypass host/chain         │
│                    │                             │ detection — an Alchemy override on a         │
│                    │                             │ non-Alchemy host or unsupported chain        │
│                    │                             │ resolves to the STANDARD method (recorded in │
│                    │                             │ the decision diagnostics, never silently     │
│                    │                             │ sent); only the two permitted methods are    │
│                    │                             │ accepted — an obsolete or unknown value      │
│                    │                             │ fails closed                                 │
└────────────────────┴─────────────────────────────┴──────────────────────────────────────────────┘

DSS-WO-ENG-019 §A: only two pending-subscription methods are permitted —
``newPendingTransactions`` and ``alchemy_pendingTransactions``. The former
``drpc_pendingTransactions`` method was removed with its selection branch:
dRPC is still identified for diagnostics/status, but provider identification
no longer selects a dRPC-specific subscription, and the standard
hash-notification path (hash → ``eth_getTransactionByHash`` → local
filtering → queue) is the one exercised by the watcher regression.

DO NOT claim live provider acceptance from documentation or mocked tests:
whether an endpoint accepts the selected subscription (and what it actually
streams) is only provable from a live session — the JSON-RPC handshake
validation in the watcher surfaces any rejection loudly instead of guessing.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class PendingStreamConfig:
    chain_id: int
    name: str
    url: str
    subscription: str = "newPendingTransactions"
    enabled: bool = True
    priority: int = 1


# DSS-WO-MI-106 WS-A: reconciled against the provider's own documentation
# (alchemy.com/docs/reference/alchemy-pendingtransactions, retrieved 2026-11):
# the filtered ``alchemy_pendingTransactions`` subscription is documented as
# supported on ETH Mainnet, ETH Sepolia and Matic (Polygon) Mainnet ONLY. The
# pre-MI-106 set also listed Arbitrum (42161) and Optimism (10), which the
# documentation does NOT — there the filtered subscription is rejected with a
# JSON-RPC error, which the old watcher silently swallowed (it logged
# "Subscribed" before any acknowledgement and treated the error response as
# noise), producing a connected-but-permanently-silent stream. MI-106-R1:
# method selection is resolved per PROVIDER from the effective endpoint URL.
ALCHEMY_FILTERED_PENDING_CHAINS = frozenset({1, 11155111, 137})

# Documented filter limit: "A maximum of 1000 addresses can be added in the
# addresses filter" — 1k UNIQUE addresses COMBINED across fromAddress and
# toAddress. The watcher therefore snapshots at most this many addresses into
# ``toAddress`` and records a truncation when the configured set exceeds it.
ALCHEMY_FILTER_ADDRESS_LIMIT = 1000

# The provider documents NO way to modify a subscription's address filter after
# it is established — the only lifecycle operation is unsubscribe/resubscribe.
# The watcher therefore treats the server-side filter as FIXED at subscribe
# time (the configured router set, stable for the process lifetime) and keeps
# dynamically learned addresses as LOCAL acceptance filters only.
ALCHEMY_FILTER_FIXED_AT_SUBSCRIBE = True

STANDARD_PENDING_SUBSCRIPTION = "newPendingTransactions"
ALCHEMY_PENDING_SUBSCRIPTION = "alchemy_pendingTransactions"

# DSS-WO-ENG-019 §A: exactly these two methods are permitted. The former
# ``drpc_pendingTransactions`` is obsolete — an explicit override carrying it
# (or any other unknown value) fails closed.
VALID_SUBSCRIPTION_METHODS = frozenset({
    STANDARD_PENDING_SUBSCRIPTION,
    ALCHEMY_PENDING_SUBSCRIPTION,
})


def provider_for_url(url: str | None) -> str:
    """Identify the provider from the EFFECTIVE websocket endpoint host.

    "alchemy" / "drpc" are recognized from the hostname; anything else is an
    explicit, fail-closed ``unknown`` — no provider-specific method is sent
    speculatively for it."""
    if not url:
        return "unknown"
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return "unknown"
    if "alchemy" in host:
        return "alchemy"
    if "drpc" in host:
        return "drpc"
    return "unknown"


def subscription_for(
    chain_id: int,
    url: str | None = None,
    *,
    prefer_filtered: bool = True,
    override: str | None = None,
) -> str:
    """Select the pending-transaction subscription method for the endpoint.

    ``url`` is the EFFECTIVE websocket endpoint (not just the chain). Without a
    recognizable provider the standard method is returned — a deliberate
    selection, never a speculative provider-specific one. ``override`` (the
    MEMPOOL_PENDING_SUBSCRIPTION setting) selects the method for that endpoint
    explicitly; it must be a known method name.

    DSS-WO-ENG-019-R2 §A — selection is HOST-BOUND: an override can never
    bypass host/chain detection. The Alchemy-specific method is sent ONLY to
    Alchemy hosts on the documented supported-chain set (with the filtered
    subscription preferred); an Alchemy override on a non-Alchemy host
    (including dRPC and unknown providers) or an unsupported chain resolves
    to the STANDARD method — the incompatible method is never silently sent,
    and the downgrade is made visible in the caller's diagnostics (see
    ``build_subscription_params``' decision record). A standard-method
    override remains standard on any host. Invalid and obsolete method values
    still fail closed."""
    if override and override != "auto":
        if override not in VALID_SUBSCRIPTION_METHODS:
            raise ValueError(
                f"MEMPOOL_PENDING_SUBSCRIPTION={override!r} is not a valid pending "
                f"subscription method {sorted(VALID_SUBSCRIPTION_METHODS)}"
            )
        if override == ALCHEMY_PENDING_SUBSCRIPTION and not (
            prefer_filtered
            and provider_for_url(url) == "alchemy"
            and int(chain_id) in ALCHEMY_FILTERED_PENDING_CHAINS
        ):
            # R2 §A: an incompatible Alchemy override is never sent — the
            # Alchemy method stays restricted to Alchemy hosts on the
            # documented supported-chain set; resolve to the standard method.
            return STANDARD_PENDING_SUBSCRIPTION
        return override
    provider = provider_for_url(url)
    if prefer_filtered and provider == "alchemy" and int(chain_id) in ALCHEMY_FILTERED_PENDING_CHAINS:
        return ALCHEMY_PENDING_SUBSCRIPTION
    # DSS-WO-ENG-019 §A: every non-Alchemy endpoint — including dRPC — uses
    # the standard method; provider identification never selects a
    # dRPC-specific subscription.
    return STANDARD_PENDING_SUBSCRIPTION


def build_subscription_params(
    chain_id: int,
    targets: set[str],
    *,
    url: str | None = None,
    prefer_filtered: bool = True,
    override: str | None = None,
) -> tuple[str, list, dict]:
    """Return (subscription, params, decision) for an eth_subscribe request.

    The filter shape follows the provider documentation — for Alchemy's
    filtered pending subscription ``{"toAddress": [...], "hashesOnly": false}``
    capped at the documented 1000-address limit (truncation is reported by the
    caller's counters, never applied silently). No filter object is attached
    for methods whose filter support is not established or that have no
    filter parameter at all (the standard subscription); the watcher's local
    target/stalked filtering remains the narrowing mechanism there, and each
    standard-method hash notification is retrieved via
    ``eth_getTransactionByHash``. Full transaction objects are requested only
    where a narrow server-side filter is established, avoiding that
    round-trip per notification."""
    subscription = subscription_for(
        chain_id, url, prefer_filtered=prefer_filtered, override=override
    )
    params: list = [subscription]
    provider = provider_for_url(url)
    filter_obj = None
    if subscription == ALCHEMY_PENDING_SUBSCRIPTION:
        chosen = sorted({a.lower() for a in targets if a})[:ALCHEMY_FILTER_ADDRESS_LIMIT]
        filter_obj = {"toAddress": chosen, "hashesOnly": False}
        params.append(filter_obj)
    decision = {
        "provider": provider,
        "method": subscription,
        "filter_attached": filter_obj is not None,
        "filter_addresses": len(filter_obj["toAddress"]) if filter_obj else 0,
        "override_used": bool(override and override != "auto"),
        # R2 §A: an explicit Alchemy override that the host/chain detection
        # does not permit is downgraded to the standard method — the
        # incompatible method is never silently sent, and the downgrade is
        # recorded here (watcher logs and status() carry this record).
        "override_downgraded_to_standard": bool(
            override
            and override != "auto"
            and override == ALCHEMY_PENDING_SUBSCRIPTION
            and subscription == STANDARD_PENDING_SUBSCRIPTION
        ),
        "reason": (
            "explicit MEMPOOL_PENDING_SUBSCRIPTION override"
            if override and override != "auto"
            else f"provider={provider} chain={chain_id} documented-support decision"
        ),
    }
    if decision["override_downgraded_to_standard"]:
        decision["reason"] = (
            f"explicit alchemy_pendingTransactions override is incompatible with "
            f"provider={provider} chain={chain_id} (documented supported set only) "
            f"— resolved to the standard method, never sent as Alchemy"
        )
    return subscription, params, decision


def build_streams(
    chain_id: int,
    ws_urls: list[str],
    *,
    prefer_filtered: bool = True,
    override: str | None = None,
) -> list[PendingStreamConfig]:
    return [
        PendingStreamConfig(
            chain_id=int(chain_id), name=f"ws-{i}", url=url,
            subscription=subscription_for(
                chain_id, url, prefer_filtered=prefer_filtered, override=override),
            priority=i,
        )
        for i, url in enumerate(ws_urls)
        if url
    ]
