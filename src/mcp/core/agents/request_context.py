# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Resolved per-request policy for the chat/retrieval seam (E1 Phase 1).

The E1 audit's unifying root cause: cross-cutting request policy — consumer
domain isolation, Private-Mode gating, per-request retrieval directives — was
enforced only in the canonical ``/agent/query`` handler, so every alternate
transport (MCP, A2A, legacy ``/query``, custom-agents, ``/agent/memory/recall``,
automations) re-entered the pipeline having dropped some of it.

:class:`RequestContext` is the single resolved policy object. It is constructed
exactly once at each transport boundary (app-layer, where Redis / request
headers / ``CONSUMER_REGISTRY`` are reachable — see
``app.services.request_policy.build_request_context``) and threaded into the
shared guarded retrieval seam (``core.agents.guarded_retrieval``), which enforces
it. This lives in ``core/`` and imports nothing from ``app/`` (the import-linter
boundary): the transport reads the ambient state and passes a *snapshot* in,
mirroring the ``create_memory_fn`` DI pattern already used by the streaming
verifier.
"""
from __future__ import annotations

from dataclasses import dataclass

# Private-Mode level at which KB/memory retrieval must be bypassed server-side
# ("skip KB"). Mirrors app/services/private_mode.py + the web client's tiers.
PRIVATE_MODE_SKIP_KB_LEVEL = 2


class ConsumerScopeRestricted(PermissionError):
    """The consumer's scope does not reach the surface it asked for (a 403, never an empty 200)."""


@dataclass(frozen=True)
class RequestContext:
    """Immutable snapshot of the policy a single request must be evaluated under.

    ``allowed_domains`` is a tuple (or ``None`` = all domains) so the context is
    hashable/frozen; the guarded seam converts back to a list for the retrieval
    call. ``private_level`` is the global Private-Mode level read once at the
    boundary (0 = off).
    """

    client_id: str = "gui"
    allowed_domains: tuple[str, ...] | None = None
    strict_domains: bool = False
    # Per-domain record_type allow (the registry's ``record_types``): in a
    # listed domain the consumer reads only rows of those types. Tuples so the
    # context stays hashable; ``domain_record_types_dict`` is the call shape.
    domain_record_types: tuple[tuple[str, tuple[str, ...]], ...] | None = None
    private_level: int = 0
    skip_cache: bool = False
    metadata_filter: dict | None = None
    budget_seconds: float | None = None
    rag_mode: str = "manual"
    # Explicit registry ``memory_write``. None means the key was absent and
    # ``allows_memory_write`` derives it from a conversations write grant.
    memory_write: bool | None = None
    # Explicit registry ``write_domains``. None means the key was absent and
    # corpus writes follow ``allowed_domains`` minus record-typed reads. An
    # empty tuple writes no corpus domain. The list does not narrow reads.
    write_domains: tuple[str, ...] | None = None
    # Explicit registry ``write_only_domains``. None means the key was absent.
    # These domains are writable and are not a read grant. An empty tuple
    # adds nothing. ``allowed_domains_list`` does not consult this field.
    write_only_domains: tuple[str, ...] | None = None

    @property
    def blocks_kb(self) -> bool:
        """True when Private Mode forbids KB/memory retrieval for this request."""
        return self.private_level >= PRIVATE_MODE_SKIP_KB_LEVEL

    @property
    def allows_memory(self) -> bool:
        """Memory is the owner's data: a strict scope reaches it only by naming ``conversations``."""
        return not (
            self.strict_domains
            and self.allowed_domains is not None
            and "conversations" not in self.allowed_domains
        )

    def allowed_domains_list(self) -> list[str] | None:
        return list(self.allowed_domains) if self.allowed_domains is not None else None

    def allows_memory_write(self) -> bool:
        """Whether this consumer may write memories.

        An explicit registry ``memory_write`` wins. When the key is absent,
        the consumer may write memories exactly when it may write the
        ``conversations`` domain under the existing write rule:
        ``allowed_domains`` is None, or ``conversations`` is listed and is
        not a record-typed read grant. Callers that need memory writes
        without a conversations read set the key true instead of adding
        the domain.
        """
        if self.memory_write is not None:
            return self.memory_write
        if self.allowed_domains is None:
            return True
        read_only = {domain for domain, _types in (self.domain_record_types or ())}
        return "conversations" in self.allowed_domains and "conversations" not in read_only

    def domain_record_types_dict(self) -> dict[str, list[str]] | None:
        if self.domain_record_types is None:
            return None
        return {domain: list(types) for domain, types in self.domain_record_types}

    def write_domains_list(self) -> list[str] | None:
        """The registry ``write_domains`` list, or None when the key is absent.

        An empty list is present and means no corpus domain is writable. It is
        not the absent-key grant.
        """
        if self.write_domains is None:
            return None
        return list(self.write_domains)

    def write_only_domains_list(self) -> list[str] | None:
        """The registry ``write_only_domains`` list, or None when the key is absent.

        An empty list is present and adds no domain. It is not a read grant.
        """
        if self.write_only_domains is None:
            return None
        return list(self.write_only_domains)
