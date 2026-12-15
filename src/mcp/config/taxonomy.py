# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Domain taxonomy, supported extensions, and cross-domain affinity."""
from __future__ import annotations

import json
import os
from typing import Any

# ---------------------------------------------------------------------------
# Hierarchical Taxonomy (domains -> sub-categories -> tags)
# ---------------------------------------------------------------------------
TAXONOMY = {
    "coding": {
        "description": "Source code, scripts, technical documentation",
        "icon": "code",
        "sub_categories": ["python", "javascript", "devops", "architecture", "general"],
    },
    "finance": {
        "description": "Financial documents, tax records, budgets",
        "icon": "dollar-sign",
        # Trading agent memory is NOT a finance sub_category. It is an
        # operational domain (`trading`) granted only to `trading-agent` and
        # kept out of TAXONOMY (suite-contracts 2026-09-17), same as anneal_*.
        "sub_categories": ["tax", "investments", "budgets", "receipts", "general"],
    },
    "projects": {
        "description": "Project plans, meeting notes, specifications",
        "icon": "folder",
        "sub_categories": ["active", "archived", "proposals", "general"],
    },
    "personal": {
        "description": "Personal notes, journal entries, health records",
        "icon": "user",
        # `career` (Phase 5.2): resumes / job notes / reviews are a personal
        # sub_category, not a top-level domain.
        "sub_categories": ["notes", "health", "travel", "career", "general"],
    },
    "general": {
        "description": "Uncategorized or cross-domain content",
        "icon": "file",
        "sub_categories": ["general"],
    },
    "media": {
        "description": "Links to commercial media. The book text is not stored here.",
        "icon": "book",
        "sub_categories": ["general"],
    },
    "conversations": {
        "description": "Extracted memories from chat sessions",
        "icon": "message-circle",
        "sub_categories": ["facts", "decisions", "preferences", "action-items", "general"],
    },
    # ── Pro-tier connector domains (Phases D-J) ────────────────────
    # Each Pro-tier ingest connector writes into its own domain so
    # retrieval can filter by source and the RAG weights UI can
    # surface per-domain weights (kb:<domain> keys).
    "notes": {
        "description": "Apple Notes (and other note-app content)",
        "icon": "sticky-note",
        "sub_categories": ["apple_notes", "general"],
    },
    "mail": {
        "description": "Email messages from Apple Mail / Gmail / Outlook",
        "icon": "mail",
        "sub_categories": ["apple_mail", "gmail", "outlook", "general"],
    },
    "messages": {
        "description": "iMessage conversations (privacy-gated; requires private_mode Level 2+)",
        "icon": "message-square",
        "sub_categories": ["imessage", "general"],
    },
    "meetings": {
        "description": "Meeting recordings: transcripts + speaker diarization + calendar stitching",
        "icon": "mic",
        "sub_categories": ["recorded", "summary", "general"],
    },
    "inbox": {
        "description": "AI-triaged inbox threads (urgent / actionable / personal / newsletter / promo / spam)",
        "icon": "inbox",
        "sub_categories": ["urgent", "actionable", "personal", "newsletter", "promo", "spam", "general"],
    },
    "digests": {
        "description": "Cerid daily/weekly synthesis digests (Phase K)",
        "icon": "calendar-days",
        "sub_categories": ["daily", "weekly", "general"],
    },
    "calendar": {
        "description": "Calendar events and reminders",
        "icon": "calendar",
        "sub_categories": ["meetings", "deadlines", "personal", "general"],
    },
}

# User-defined custom domains via env var (JSON object with same shape as TAXONOMY entries)
_custom_domains_raw = os.getenv("CERID_CUSTOM_DOMAINS", "")
if _custom_domains_raw:
    try:
        _custom = json.loads(_custom_domains_raw)
        if isinstance(_custom, dict):
            TAXONOMY.update(_custom)
    except (json.JSONDecodeError, TypeError):
        pass  # silently ignore malformed custom domains

DOMAINS = list(TAXONOMY.keys())
# The domains defined in code. DOMAINS grows at run time (rehydrated :Domain
# nodes, POST /taxonomy/domain); this set does not, which is how
# utils.domain_privacy tells a consumer's operational domain from the owner's.
BUILTIN_DOMAINS = frozenset(TAXONOMY)
DEFAULT_DOMAIN = "general"
DEFAULT_SUB_CATEGORY = "general"
INBOX_DOMAIN = "inbox"  # files here trigger AI categorization


def collection_name(domain: str, *, namespace: str | None = None) -> str:
    """ChromaDB collection name for a given domain.

    When ``namespace`` is provided (or ``KB_NAMESPACE`` env var is set to
    something other than ``"default"``), collections are prefixed for
    multi-KB isolation: ``kb_{namespace}_{domain}``.

    Backward compatible: default namespace uses legacy ``domain_{slug}`` format.
    """
    import os

    ns = namespace or os.getenv("KB_NAMESPACE", "")
    slug = domain.replace(" ", "_").lower()
    if ns and ns != "default":
        return f"kb_{ns}_{slug}"
    return f"domain_{slug}"


# ---------------------------------------------------------------------------
# Supported file extensions (mapped to parser functions in utils/parsers.py)
# ---------------------------------------------------------------------------
SUPPORTED_EXTENSIONS = {
    # Documents
    ".pdf", ".docx", ".xlsx", ".pptx", ".csv", ".tsv",
    # Legacy Microsoft and the macro/slideshow packages of the same formats
    ".doc", ".dot", ".xls", ".xlt", ".ppt", ".pps", ".pot",
    ".docm", ".xlsm", ".pptm", ".ppsx",
    ".wps", ".pub", ".mpp", ".vsd", ".wpd", ".xfdl",
    # Legacy Apple and other text containers seen beside those
    ".pages", ".cwk", ".webarchive", ".graffle", ".ichat",
    ".ai", ".eps", ".mht", ".mhtml", ".abw",
    # Wrappers around those documents. StuffIt X is recognized and not expanded.
    ".zip", ".tar", ".gz", ".gzip", ".tgz", ".bz2", ".tbz", ".tbz2",
    ".hqx", ".bin", ".sit", ".sea", ".sitx", ".rsrc",
    # Rich text. EPUB stays in the parser registry and off this list:
    # a mass pass must not extract book text. Commercial packages are links.
    ".rtf",
    # Email
    ".eml", ".mbox", ".msg",
    # Text / markup
    ".txt", ".md", ".rst", ".log",
    ".html", ".htm", ".xml",
    # Code
    ".py", ".js", ".ts", ".jsx", ".tsx",
    ".java", ".go", ".rs", ".rb", ".cpp", ".c", ".h", ".cs",
    ".sql", ".r", ".swift", ".kt",
    ".sh", ".bash",
    # Config / data
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
}

# ---------------------------------------------------------------------------
# Cross-Domain Connections
# ---------------------------------------------------------------------------
DOMAIN_AFFINITY = {
    "coding":        {"projects": 0.6},
    "projects":      {"coding": 0.6, "finance": 0.4},
    "finance":       {"projects": 0.4},
    "personal":      {"general": 0.5, "conversations": 0.3, "calendar": 0.4},
    "general":       {"personal": 0.5, "conversations": 0.3},
    "conversations": {"personal": 0.3, "general": 0.3},
    "calendar":      {"personal": 0.4, "meetings": 0.5},
}
CROSS_DOMAIN_DEFAULT_AFFINITY = 0.2   # weight for domain pairs not in DOMAIN_AFFINITY


# ---------------------------------------------------------------------------
# Per-Domain Tag Vocabulary (controlled vocabulary for constrained tagging)
# ---------------------------------------------------------------------------
# Tags in the vocabulary are preferred during AI categorization and surfaced
# first in typeahead suggestions.  Free-form tags are still allowed but
# vocabulary tags are boosted in quality scoring.
TAG_VOCABULARY: dict[str, list[str]] = {
    "coding": [
        "python", "javascript", "typescript", "docker", "api", "cli",
        "testing", "debugging", "refactoring", "architecture", "database",
        "security", "performance", "ci-cd", "git", "frontend", "backend",
        "documentation", "config", "automation", "data-pipeline",
    ],
    "finance": [
        "tax-return", "invoice", "receipt", "budget", "investment",
        "expense", "income", "bank-statement", "tax-deduction", "payroll",
        "insurance", "retirement", "mortgage", "credit-card", "report",
    ],
    "projects": [
        "meeting-notes", "specification", "proposal", "roadmap", "design",
        "requirements", "milestone", "retrospective", "status-update",
        "architecture", "timeline", "stakeholder", "risk", "deliverable",
    ],
    "personal": [
        "journal", "health", "travel", "recipe", "workout", "meditation",
        "goal", "habit", "book-notes", "learning", "family", "gratitude",
        "planning", "reflection", "inspiration",
    ],
    "general": [
        "reference", "tutorial", "how-to", "research", "notes",
        "bookmark", "template", "cheatsheet", "summary", "faq",
    ],
    # Links only. The book text is not stored in this domain.
    "media": [
        "link", "catalog", "book", "film", "album", "podcast",
        "article", "edition", "creator", "title", "series", "reference",
    ],
    "conversations": [
        "fact", "decision", "preference", "action-item", "insight",
        "question", "recommendation", "follow-up", "context", "memory",
    ],
    # Pro-tier connector domains (Phases D–J). Each entry mirrors the
    # tag bias the AI categorizer should apply when a new artifact
    # lands in that domain. Vocabularies kept short — connectors carry
    # their own metadata which dominates the categorizer's choice.
    "notes": [
        "note", "idea", "draft", "todo", "list", "quote",
        "highlight", "fleeting", "snippet", "memo", "outline",
        "annotation", "bookmark",
    ],
    "mail": [
        "thread", "reply", "newsletter", "receipt", "notification",
        "calendar-invite", "personal", "work", "promotional",
        "automated", "transactional", "subscription", "gmail", "outlook",
    ],
    "messages": [
        "chat", "thread", "group", "direct-message", "attachment",
        "voice-note", "reaction", "mention", "link-share",
        "media-share", "scheduled-message",
    ],
    "meetings": [
        "transcript", "summary", "action-item", "decision",
        "attendee", "agenda", "recording", "follow-up",
        "interview", "standup", "review",
    ],
    "inbox": [
        "urgent", "actionable", "personal", "newsletter", "promo",
        "spam", "follow-up", "triaged", "awaiting-reply",
        "scheduled", "snoozed",
    ],
    "digests": [
        "daily", "weekly", "summary", "highlights", "trending",
        "recap", "rollup", "briefing", "newsletter-summary",
        "activity-report",
    ],
    "calendar": [
        "calendar", "meeting", "deadline", "personal", "has-attendees",
        "reminder", "agenda", "attendee", "location", "recurring",
        "all-day", "invite",
    ],
}

# Consumer corpora that must not enter TAXONOMY. Affinity, rectify, and the
# owner's GUI read TAXONOMY; these domains stay reachable only by the
# consumer whose allow-list names them. Same shape as a TAXONOMY entry,
# plus the tag vocabulary _normalize_tags consults via vocabulary_for().
OPERATIONAL_ONTOLOGY: dict[str, dict[str, Any]] = {
    "anneal_lessons": {
        "description": "Lessons the executor recorded",
        "sub_categories": ["lesson", "correction", "hypothesis", "general"],
        "tags": [
            "lesson", "correction", "hypothesis", "pattern", "rule",
            "regression", "handoff", "probe", "gate", "citation",
        ],
    },
    "anneal_decisions": {
        "description": "Rulings and grants",
        "sub_categories": ["decision", "ruling", "grant", "refusal", "general"],
        "tags": [
            "decision", "ruling", "grant", "refusal", "exception",
            "deadline", "scope", "owner", "reversal", "hold",
        ],
    },
    "anneal_runs": {
        "description": "Run reports",
        "sub_categories": ["run", "report", "status", "heal", "general"],
        "tags": [
            "run", "report", "status", "heal", "quiet",
            "failure", "escalation", "schedule", "outcome", "ledger",
        ],
    },
    "anneal_conversations": {
        "description": "Executor conversation summaries",
        "sub_categories": ["conversation", "turn", "summary", "general"],
        "tags": [
            "conversation", "turn", "summary", "question", "answer",
            "correction", "context", "handoff", "follow-up", "note",
        ],
    },
    "key_pii": {
        "description": "Key PII the executor recorded",
        "sub_categories": ["general"],
        "tags": ["key-pii"],
    },
    "trading": {
        "description": "Paper-lab research notes",
        "sub_categories": ["note", "kill", "keep", "session", "general"],
        "tags": [
            "note", "kill", "keep", "session", "backtest",
            "signal", "journal", "hypothesis", "result", "risk",
        ],
    },
    "boardroom_foundation": {
        "description": "Parked boardroom foundation notes",
        "sub_categories": ["brief", "decision", "general"],
        "tags": [
            "brief", "decision", "note", "agenda", "minute",
            "risk", "budget", "owner", "parked", "reference",
        ],
    },
    "boardroom_routing_examples": {
        "description": "Parked routing examples",
        "sub_categories": ["example", "general"],
        "tags": [
            "example", "route", "prompt", "case", "counterexample",
            "pattern", "fixture", "note", "reference", "parked",
        ],
    },
    "boardroom_campaigns": {
        "description": "Parked campaign notes",
        "sub_categories": ["campaign", "general"],
        "tags": [
            "campaign", "audience", "channel", "brief", "result",
            "note", "schedule", "copy", "reference", "parked",
        ],
    },
    "cerid_ai_business": {
        "description": "Parked business notes",
        "sub_categories": ["note", "general"],
        "tags": [
            "note", "pricing", "license", "customer", "roadmap",
            "parked", "decision", "reference", "risk", "archive",
        ],
    },
}


def domain_spec(domain: str) -> dict[str, Any] | None:
    """The ontology entry for a domain.

    Operational domains win even when boot rehydration has copied their
    ``:Domain`` node into TAXONOMY. That node exists so admin paths can see
    the collection. Its sub-categories are historical path labels, not the shelf.
    """
    entry = OPERATIONAL_ONTOLOGY.get(domain)
    if entry is not None:
        return entry
    return TAXONOMY.get(domain)


def sub_categories_for(domain: str) -> list[str]:
    entry = domain_spec(domain)
    if not entry:
        return []
    return list(entry.get("sub_categories") or ["general"])


def vocabulary_for(domain: str) -> list[str]:
    """Preferred tags. TAXONOMY domains use TAG_VOCABULARY; operational domains use their own list."""
    tags = TAG_VOCABULARY.get(domain)
    if tags:
        return list(tags)
    entry = OPERATIONAL_ONTOLOGY.get(domain) or {}
    return [t for t in entry.get("tags") or [] if isinstance(t, str)]


def known_domain(domain: str) -> bool:
    return domain in TAXONOMY or domain in OPERATIONAL_ONTOLOGY or domain in DOMAINS


def corpus_domain(domain: str) -> bool:
    """False for an operational domain whose records live outside the corpus
    (``"corpus": False``): ingest refuses it, whoever asks."""
    return (OPERATIONAL_ONTOLOGY.get(domain) or {}).get("corpus", True) is not False
