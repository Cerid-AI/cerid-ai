# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Mask definite key-PII and secret spans in text stored before ingest masked.

Walks every domain's Chroma chunks and HyPE questions (each changed chunk is
re-embedded, and its BM25 and sparse rows rewritten) and the Neo4j text that
came from content (artifact summaries and keywords, memory text). Each masked
value goes to the protected span store, encrypted, before its text is
rewritten; candidate spans queue for review.

Default is a dry run: counts by domain and kind, nothing written. ``--apply``
also needs ``--i-have-a-backup``, ``CERID_SPAN_KEY`` and a valid
``CERID_ENCRYPTION_KEY``. Running it again changes nothing: masking never
re-detects inside a token.

Usage (inside the MCP tree, ``src/mcp`` on ``PYTHONPATH``):

    python -m scripts.mask_existing_spans
    python -m scripts.mask_existing_spans --apply --i-have-a-backup
    python -m scripts.mask_existing_spans --remask [--apply --i-have-a-backup]

``--remask`` repairs text masked by an older detector: a stored token is put back to its value only when the store
records that span id for the row's owner (one audited unmask per text), and the text is masked again with the current
detector, so a known value keeps its token and id and a value that is no longer masked returns as written. Each span id
left unmasked is reported and audited by kind and last four, never by value. A dry run masks in the stored token form
too, so its "changed" count is the real one. An unusable span registry stops the run.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from core.privacy.spans import TOKEN_RE, MaskedSpan, mask_text

_COLLECTION_PREFIX = "domain_"
_HYPE_SUFFIX = "_hype"


def stored_domains(chroma: Any) -> list[str]:
    """Every domain with a chunk collection, operational ones included."""
    names = [getattr(c, "name", c) for c in chroma.list_collections()]
    return sorted(
        n[len(_COLLECTION_PREFIX):] for n in names
        if isinstance(n, str) and n.startswith(_COLLECTION_PREFIX) and not n.endswith(_HYPE_SUFFIX)
    )


def mask_existing(chroma: Any, driver: Any, *, apply: bool, remask: bool = False) -> dict[str, Any]:
    from app.services.span_rewrite import RewriteCounts, invalidate_after_rewrite, rewrite_domain, rewrite_graph
    from core.privacy.registry import known_values
    from core.privacy.store import get_span_store, mask_for_store, store_ready

    known = known_values()
    if not known.ready:
        raise SystemExit(f"the span registry is unavailable ({known.reason}); masking would miss known values")
    if (apply or remask) and not store_ready():
        raise SystemExit("--apply and --remask need CERID_SPAN_KEY and a valid CERID_ENCRYPTION_KEY")
    store = get_span_store() if (apply or remask) else None

    def transform(text: str) -> tuple[str, list[MaskedSpan]]:
        # The stored token form in a dry run too, so "changed" counts real rewrites.
        return mask_for_store(text, known) if store is not None else mask_text(text, "definite", known=known)

    left_unmasked: list[dict[str, str]] = []
    owner_transform = _remasker(store, known, left_unmasked) if remask else None

    report: dict[str, Any] = {"apply": apply, "remask": remask, "domains": {}, "graph": {}}
    for domain in stored_domains(chroma):
        def keep(owner: str, text: str, spans: list[MaskedSpan], _domain: str = domain) -> None:
            assert store is not None
            store.record_spans(spans, owner, _domain)

        counts: RewriteCounts = rewrite_domain(
            chroma, domain, transform, apply=apply, on_spans=keep if apply else None,
            owner_transform=owner_transform,
        )
        if apply and counts.changed:
            invalidate_after_rewrite(f"spans.backfill:{domain}", domain)
        report["domains"][domain] = {
            "chunks_scanned": counts.scanned,
            "chunks_changed": counts.changed,
            "by_kind": dict(counts.by_kind),
            "errors": counts.errors,
        }

    def keep_graph(owner_id: str, text: str, spans: list[MaskedSpan]) -> None:
        assert store is not None
        store.record_spans(spans, owner_id, "")

    graph = rewrite_graph(driver, transform, apply=apply, on_spans=keep_graph if apply else None,
                          owner_transform=owner_transform)
    if apply and graph.changed:
        invalidate_after_rewrite("spans.backfill:graph", None)
    report["graph"] = {"scanned": graph.scanned, "changed": graph.changed, "by_kind": dict(graph.by_kind)}
    if remask:
        report["left_unmasked"] = left_unmasked
    return report


def _remasker(store: Any, known: Any, left_unmasked: list[dict[str, str]]) -> Any:
    """Per owner: put back only the tokens the store records for that owner, mask
    again with the current detector, and report (and audit) each span id that
    stays unmasked, by kind and last four, never its value."""
    from core.privacy.store import mask_for_store, unmask
    from core.utils.audit_log import audit

    linked: dict[str, set[str]] = {}
    reported: set[tuple[str, str]] = set()

    def for_owner(owner: str) -> Any:
        if owner not in linked:
            linked[owner] = store.linked(owner)
        mine = linked[owner]

        def transform(text: str) -> tuple[str, list[MaskedSpan]]:
            # A PIN token is never put back: it stays as it is.
            tokens = [(m.group(0), m.group(1), (m.group(2) or "").strip(" •"), m.group(3).strip())
                      for m in TOKEN_RE.finditer(text) if m.group(3) and m.group(1) != "pin"]
            ids = [sid for _, _, _, sid in tokens if sid in mine]
            if not ids:
                return mask_for_store(text, known)
            held = unmask(ids, client="maintenance", reason="remask: known-values detector 2026-12-08")

            # Each restored value's place in the restored text: it stays masked
            # when a new span covers it, whatever that span's id now is.
            parts: list[str] = []
            placed: list[tuple[str, int, int]] = []
            pos = cursor = 0
            for m in TOKEN_RE.finditer(text):
                sid = m.group(3).strip() if m.group(3) else ""
                value = held.get(sid, {}).get("value") if sid in mine and m.group(1) != "pin" else None
                piece = value if isinstance(value, str) else m.group(0)
                parts.append(text[cursor:m.start()])
                pos += m.start() - cursor
                if isinstance(value, str):
                    placed.append((sid, pos, pos + len(piece)))
                parts.append(piece)
                pos += len(piece)
                cursor = m.end()
            parts.append(text[cursor:])
            masked, spans = mask_for_store("".join(parts), known)
            uncovered = {sid for sid, start, end in placed
                         if not any(sp.start <= start and end <= sp.end for sp in spans)}
            for _, kind, tail, sid in tokens:
                if sid in uncovered and (owner, sid) not in reported:
                    reported.add((owner, sid))
                    row = {"span_id": sid, "kind": kind, "last4": tail, "owner": owner}
                    left_unmasked.append(row)
                    audit("spans.remask.unmasked", actor="maintenance", target=sid, detail=row)
            return masked, spans

        return transform

    return for_owner


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="rewrite stored text (default: dry run)")
    parser.add_argument("--remask", action="store_true", help="put stored tokens back to their values and mask again with the current detector")
    parser.add_argument("--i-have-a-backup", action="store_true", dest="backed_up",
                        help="required with --apply: Chroma, BM25 and Neo4j are rewritten in place")
    args = parser.parse_args(argv)
    if args.apply and not args.backed_up:
        parser.error("--apply rewrites stored text in place; take a backup and pass --i-have-a-backup")

    from app.deps import get_chroma, get_neo4j

    report = mask_existing(get_chroma(), get_neo4j(), apply=args.apply, remask=args.remask)
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
