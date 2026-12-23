"""Buyer agent building blocks (M5 wave 1).

=================  ===========================================================================
module             role
=================  ===========================================================================
``events``         ``AgentEvent`` stream per session (``EventBus``), event types, session states
``intent``         rule-based ``parse_intent`` → ``ShoppingIntent``; ``intent_to_search_args``
``ranking``        explainable, deterministic ``rank_candidates``
``wallet``         ``QueryBudget``, ``SpendLedger``, ``Approval``, ``BuyerWallet`` (approval gate)
``trust``          ``TrustStore``: registry discovery, vendor keys, signature verification
``vendor_session`` ``VendorSession``: one vendor over MCP with HTTP 402 handled
``mirror``         ``CatalogMirror``: SQLite catalog mirror (full/delta sync, digest, successors)
``orders``         ``OrderBook``: SQLite orders, receipts, verified callbacks, reorder lines
``llm``            optional ``ClaudeAdvisor`` (import ``ashre.buyer.llm`` explicitly)
``agent``          ``BuyerAgent`` / ``BuyerSession``: whole sessions (M5 wave 2) built from the above
=================  ===========================================================================
"""

from .agent import (
    BuyerAgent,
    BuyerAgentError,
    BuyerSession,
    CallbackResult,
    Offer,
    OfferExpired,
    OfferNotFound,
    OrderNotFound,
    ProductRef,
    SessionNotFound,
    SessionStateError,
    ShoppingRequest,
    Substitution,
)
from .events import (
    ACTOR_BUYER,
    ACTOR_PSP,
    ACTOR_REGISTRY,
    ACTOR_SHOPPER,
    AgentEvent,
    AgentEventType,
    EventBus,
    EventBusClosed,
    SessionState,
)
from .intent import ShoppingIntent, intent_to_search_args, parse_intent
from .mirror import CatalogMirror, MirrorError, SuccessorResolution, SyncResult
from .orders import CallbackOutcome, OrderBook, OrderRecord, ReorderLine
from .ranking import Candidate, ScoreBreakdown, ScoredCandidate, rank_candidates
from .trust import RegistryUnavailable, TrustError, TrustStore, UntrustedVendor, VerificationResult, Verified
from .vendor_session import (
    AccessError,
    AccessOutcome,
    ChallengeMismatch,
    PlacedOrder,
    QuoteRejected,
    SignedQuote,
    VendorProtocolError,
    VendorSession,
    VendorSessionError,
    VendorToolError,
    VendorUnavailable,
)
from .wallet import (
    Approval,
    ApprovalRequired,
    BudgetExceeded,
    BuyerWallet,
    InvalidQuote,
    MethodNotAccepted,
    PaymentFailed,
    PaymentProcessorError,
    QueryBudget,
    QuoteExpired,
    SpendEntry,
    SpendLedger,
    UnverifiedQuote,
    WalletError,
    quote_problems,
)

__all__ = [
    "BuyerAgent", "BuyerAgentError", "BuyerSession", "CallbackResult", "Offer", "OfferExpired", "OfferNotFound",
    "OrderNotFound", "ProductRef", "SessionNotFound", "SessionStateError", "ShoppingRequest", "Substitution",
    "ACTOR_BUYER", "ACTOR_PSP", "ACTOR_REGISTRY", "ACTOR_SHOPPER", "AgentEvent", "AgentEventType", "EventBus",
    "EventBusClosed", "SessionState",
    "ShoppingIntent", "intent_to_search_args", "parse_intent",
    "CatalogMirror", "MirrorError", "SuccessorResolution", "SyncResult",
    "CallbackOutcome", "OrderBook", "OrderRecord", "ReorderLine",
    "Candidate", "ScoreBreakdown", "ScoredCandidate", "rank_candidates",
    "RegistryUnavailable", "TrustError", "TrustStore", "UntrustedVendor", "VerificationResult", "Verified",
    "AccessError", "AccessOutcome", "ChallengeMismatch", "PlacedOrder", "QuoteRejected", "SignedQuote",
    "VendorProtocolError", "VendorSession", "VendorSessionError", "VendorToolError", "VendorUnavailable",
    "Approval", "ApprovalRequired", "BudgetExceeded", "BuyerWallet", "PaymentFailed", "PaymentProcessorError",
    "QueryBudget", "QuoteExpired", "SpendEntry", "SpendLedger", "WalletError", "InvalidQuote", "MethodNotAccepted",
    "UnverifiedQuote", "quote_problems",
]
