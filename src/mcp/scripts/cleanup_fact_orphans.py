# Copyright (c) 2026 Cerid AI. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Relink or delete :Fact nodes that have no inbound HAS_FACT edge.

Default is a dry run: the count and a sample of uid / subject_id /
fact_key / value are printed, and nothing is written. ``--apply``
re-links an orphan whose ``subject_id`` names an existing :Entity, and
deletes every other orphan. It never creates an entity, and it never
deletes a fact that already has HAS_FACT.

Usage (inside the MCP tree, ``src/mcp`` on ``PYTHONPATH``):

    python -m scripts.cleanup_fact_orphans
    python -m scripts.cleanup_fact_orphans --apply
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

logger = logging.getLogger("cleanup-fact-orphans")

DRY_RUN_COMMAND = "python -m scripts.cleanup_fact_orphans"
APPLY_COMMAND = "python -m scripts.cleanup_fact_orphans --apply"

_LIST_ORPHANS = """
MATCH (f:Fact)
WHERE NOT (f)<-[:HAS_FACT]-()
RETURN f.uid AS uid,
       f.subject_id AS subject_id,
       f.fact_key AS fact_key,
       f.value AS value
ORDER BY f.uid
"""

# MATCH the entity. Do not MERGE it: a subject_id left behind by a deleted
# entity must not recreate that entity.
_RELINK_ORPHAN = """
MATCH (f:Fact {uid: $uid})
WHERE NOT (f)<-[:HAS_FACT]-()
MATCH (e:Entity {canonical_id: $subject_id})
MERGE (e)-[:HAS_FACT]->(f)
SET f.subject_id = e.canonical_id
RETURN f.uid AS uid
"""

_DELETE_ORPHAN = """
MATCH (f:Fact {uid: $uid})
WHERE NOT (f)<-[:HAS_FACT]-()
DETACH DELETE f
RETURN count(f) AS n
"""


def cleanup_fact_orphans(
    driver: Any,
    *,
    apply: bool = False,
    sample_limit: int = 20,
) -> dict[str, Any]:
    """List orphan facts. Delete or relink them only when ``apply`` is set.

    ``apply`` defaults to False. A fact that gains a HAS_FACT edge between
    the list and the write is left alone: both statements re-check the
    orphan predicate.
    """
    with driver.session() as session:
        rows = [dict(row) for row in session.run(_LIST_ORPHANS)]
    sample = rows[:sample_limit]
    if not apply:
        return {
            "dry_run": True,
            "orphan_count": len(rows),
            "sample": sample,
            "relinked": 0,
            "deleted": 0,
        }

    relinked = 0
    deleted = 0
    with driver.session() as session:
        for row in rows:
            uid = row.get("uid")
            subject_id = row.get("subject_id")
            linked = None
            if subject_id:
                linked = session.run(
                    _RELINK_ORPHAN, uid=uid, subject_id=subject_id,
                ).single()
            if linked and linked.get("uid"):
                relinked += 1
                continue
            removed = session.run(_DELETE_ORPHAN, uid=uid).single()
            if removed and int(removed.get("n") or 0):
                deleted += 1
    return {
        "dry_run": False,
        "orphan_count": len(rows),
        "sample": sample,
        "relinked": relinked,
        "deleted": deleted,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Relink orphans to an existing subject entity, or delete them. "
             "Default is a dry run.",
    )
    parser.add_argument(
        "--sample",
        type=int,
        default=20,
        help="How many orphan rows to include in the report (default 20).",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    from app.deps import get_neo4j

    report = cleanup_fact_orphans(
        get_neo4j(), apply=args.apply, sample_limit=args.sample,
    )
    print(json.dumps(report, default=str))
    logger.info(
        "fact orphans=%s relinked=%s deleted=%s dry_run=%s",
        report["orphan_count"], report["relinked"], report["deleted"], report["dry_run"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
