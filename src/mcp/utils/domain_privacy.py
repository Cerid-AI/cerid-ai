# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Domain-level retrieval privacy filter.

Content decides, never source (``~/dotfiles/docs/estate-classification.md``):
mail, messages and every other purpose domain are ordinary, because their
key-PII and secret spans are masked when they are written. The one domain
lock left is ``key_pii``, read only under a consumer's own
``key_pii_domains`` grant.

This module is the single source of truth for the filter's *definition*;
``core.agents.query_agent.multi_domain_query`` is the single site that
*applies* it to retrieval. Every KB path — /query, /sdk/v1/search, chat,
the MCP tools, decomposed sub-queries, the adjacent-domain bleed — reaches
ChromaDB through that function, so a new caller cannot open a second door
by forgetting to call ``visible_domains()`` itself.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger("ai-companion.domain_privacy")


# Read only by a consumer whose registry entry sets ``key_pii_domains``. The
# GUI, a request with no client id, and every other unrestricted caller may
# still write here (ruling 2026-12-05); this gate is on reads alone.
KEY_PII_DOMAINS: frozenset[str] = frozenset({"key_pii"})


def visible_domains(requested: list[str] | None) -> list[str] | None:
    """``requested`` without the domains locked to this caller.

    ``None`` means "no explicit narrowing" and stays None. Returns a new list.
    """
    if requested is None:
        return None
    filtered = [d for d in requested if is_domain_visible(d)]
    dropped = set(requested) - set(filtered)
    if dropped:
        logger.info("domain_privacy: hid %d read-locked domain(s): %s", len(dropped), sorted(dropped))
    return filtered


def is_domain_visible(domain: str) -> bool:
    return domain_slug(domain) not in KEY_PII_DOMAINS or key_pii_opted_in()


def operational_domains() -> frozenset[str]:
    """Domains a registered consumer owns that the code's taxonomy does not define.

    An orchestrator's or a product's corpus (``anneal_*``, ``boardroom_*``,
    ``trading``, ``key_pii``) is kept out of the taxonomy so the owner's
    retrieval never reaches it. A write-only grant is ownership too: the name
    is not on ``allowed_domains``. Builtin names in that grant stay owner
    domains, because this set subtracts ``BUILTIN_DOMAINS``. Each operational
    domain still gets a ``:Domain`` node on first ingest, and boot rehydration
    merges every such node into ``config.DOMAINS`` — which the admin, sync and
    export paths need. Retrieval must therefore not read "all domains" from
    ``config.DOMAINS``; it reads ``owner_domains()``.
    """
    import config.settings
    import config.taxonomy

    owned: set[str] = set()
    for consumer in config.settings.CONSUMER_REGISTRY.values():
        owned.update(consumer.get("allowed_domains") or ())
        owned.update(consumer.get("write_only_domains") or ())
    return frozenset(owned - config.taxonomy.BUILTIN_DOMAINS)


def owner_domains() -> list[str]:
    """What "all domains" means for retrieval: ``config.DOMAINS`` without the
    operational ones. A caller that names an operational domain still reaches it."""
    import config

    hidden = operational_domains()
    return [d for d in config.DOMAINS if d not in hidden]


def key_pii_opted_in(client_id: str | None = None) -> bool:
    """Whether this caller may read ``KEY_PII_DOMAINS``.

    Only the caller's own ``key_pii_domains`` grant opens them; no process
    flag does. ``client_id`` defaults to the request's client id.
    """
    import config.settings

    if client_id is None:
        from core.utils.tracing import get_client_id

        client_id = get_client_id()
    entry = config.settings.CONSUMER_REGISTRY.get(client_id)
    return isinstance(entry, dict) and bool(entry.get("key_pii_domains"))


def locked_read_domains(client_id: str | None = None) -> frozenset[str]:
    """The domains this caller may not read whatever its allow-list says, as slugs."""
    return frozenset() if key_pii_opted_in(client_id) else KEY_PII_DOMAINS


def domain_slug(domain: object) -> str:
    """The form a lock compares on: ``config.collection_name`` lowers the name
    and turns spaces into underscores, so "KEY PII" opens key_pii's collection.
    Surrounding and other whitespace fold the same way, which only widens the lock."""
    return re.sub(r"\s", "_", str(domain).strip()).lower()


def is_read_locked(domain: object, client_id: str | None = None) -> bool:
    locked = locked_read_domains(client_id)
    return bool(locked) and domain_slug(domain) in locked


def names_read_locked(domains: object, client_id: str | None = None) -> bool:
    """Whether a caller-named domain list reaches a domain locked to this caller."""
    if not domains or isinstance(domains, str):
        return bool(domains) and is_read_locked(domains, client_id)
    locked = locked_read_domains(client_id)
    return bool(locked) and any(domain_slug(d) in locked for d in domains)  # type: ignore[attr-defined]
