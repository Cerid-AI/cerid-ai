# Copyright (c) 2026 Justin Michaels. All rights reserved.
# SPDX-License-Identifier: FSL-1.1-ALv2

"""Neo4j taxonomy CRUD — domains, sub-categories, tags."""

from __future__ import annotations

import json
import logging
from typing import Any

from core.utils.swallowed import log_swallowed_error
from core.utils.time import utcnow_iso

logger = logging.getLogger("ai-companion.graph")


def _aggregate_domain_salience(rows: list[Any]) -> dict[str, float]:
    """Sum per-entity domain_salience maps into a per-domain salience mass.

    Each row is an entity's domain_salience (a JSON string from Neo4j, or an
    already-parsed dict). Ambient domains are already down-weighted by
    DeriveDomainsJob, so this corpus-level total reflects the salience model,
    not raw mention counts. Malformed rows are skipped (degradable).
    """
    totals: dict[str, float] = {}
    for raw in rows:
        if not raw:
            continue
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        for domain, value in parsed.items():
            try:
                totals[str(domain)] = totals.get(str(domain), 0.0) + float(value)
            except (TypeError, ValueError):
                continue
    return totals


def get_domain_counts(driver) -> dict[str, Any]:
    """Aggregate per-domain entity/artifact counts for GET /graph/domains.

    Returns a dict with:
        domains: list[{name, icon, description, in_taxonomy,
                        artifact_count, entity_count, sub_categories}]
            sub_categories: list[{name, artifact_count, entity_count}]
        uncategorized_entities: int  (orphans — no primary_domain set)
        derived_at: str | None       (max(e.domains_updated_at); None = job never ran)

    Domains with 0 entity_count are still included (artifacts exist but
    derivation hasn't run yet or all entities are orphans).
    Sorted by entity_count desc.
    """
    domains: dict[str, dict[str, Any]] = {}
    sub_entity_counts: dict[str, dict[str, int]] = {}

    with driver.session() as session:
        # 1. All Domain nodes with their artifact counts + taxonomy presence
        result = session.run(
            "MATCH (d:Domain) "
            "OPTIONAL MATCH (a:Artifact)-[:BELONGS_TO]->(d) "
            "RETURN d.name AS name, d.description AS description, "
            "d.icon AS icon, count(a) AS artifact_count "
            "ORDER BY d.name"
        )
        for record in result:
            name = record["name"]
            domains[name] = {
                "name": name,
                "icon": record["icon"],
                "description": record["description"],
                "in_taxonomy": False,  # set below via TAXONOMY config
                "artifact_count": record["artifact_count"],
                "entity_count": 0,
                "sub_categories": [],
            }

        # 2. Mark taxonomy membership
        try:
            from config.taxonomy import TAXONOMY  # noqa: PLC0415

            for d_name in domains:
                if d_name in TAXONOMY:
                    domains[d_name]["in_taxonomy"] = True
        except Exception as exc:  # noqa: BLE001 — degradable
            log_swallowed_error("db.neo4j.taxonomy", exc)

        # 3. Entity counts per primary_domain (uses entity_primary_domain_idx)
        result = session.run(
            "MATCH (e:Entity) "
            "WHERE e.primary_domain IS NOT NULL "
            "RETURN e.primary_domain AS domain, count(e) AS entity_count"
        )
        for record in result:
            d_name = record["domain"]
            if d_name not in domains:
                # Runtime-minted domain not in Domain nodes yet; create a stub
                domains[d_name] = {
                    "name": d_name,
                    "icon": None,
                    "description": None,
                    "in_taxonomy": False,
                    "artifact_count": 0,
                    "entity_count": 0,
                    "sub_categories": [],
                }
            domains[d_name]["entity_count"] = record["entity_count"]

        # 4. Uncategorized entities (orphans)
        result = session.run(
            "MATCH (e:Entity) WHERE e.primary_domain IS NULL RETURN count(e) AS cnt"
        )
        row = result.single()
        uncategorized_entities = int(row["cnt"]) if row else 0

        # 5. derived_at: max of all domains_updated_at
        result = session.run(
            "MATCH (e:Entity) WHERE e.domains_updated_at IS NOT NULL "
            "RETURN max(e.domains_updated_at) AS derived_at"
        )
        row = result.single()
        derived_at_raw = row["derived_at"] if row else None
        derived_at = str(derived_at_raw) if derived_at_raw is not None else None

        # 6. SubCategory artifact + entity counts
        result = session.run(
            "MATCH (sc:SubCategory)-[:BELONGS_TO]->(d:Domain) "
            "OPTIONAL MATCH (a:Artifact)-[:CATEGORIZED_AS]->(sc) "
            "RETURN sc.label AS label, d.name AS domain, count(a) AS artifact_count "
            "ORDER BY d.name, sc.label"
        )
        sub_artifact_counts: dict[str, dict[str, int]] = {}
        for record in result:
            d_name = record["domain"]
            sub_name = record["label"]
            if d_name not in sub_artifact_counts:
                sub_artifact_counts[d_name] = {}
            sub_artifact_counts[d_name][sub_name] = record["artifact_count"]

        # Entity counts per (primary_domain, primary_subcategory)
        result = session.run(
            "MATCH (e:Entity) "
            "WHERE e.primary_domain IS NOT NULL AND e.primary_subcategory IS NOT NULL "
            "RETURN e.primary_domain AS domain, e.primary_subcategory AS sub, "
            "count(e) AS entity_count"
        )
        for record in result:
            d_name = record["domain"]
            sub_name = record["sub"]
            if d_name not in sub_entity_counts:
                sub_entity_counts[d_name] = {}
            sub_entity_counts[d_name][sub_name] = record["entity_count"]

        # 7. Per-domain salience mass (Slice 6.2) — sum each entity's
        #    domain_salience map; orders the spine by the salience model, not
        #    raw entity counts. Zero for every domain until DeriveDomainsJob runs.
        result = session.run(
            "MATCH (e:Entity) WHERE e.domain_salience IS NOT NULL "
            "RETURN e.domain_salience AS sal"
        )
        salience_by_domain = _aggregate_domain_salience([record["sal"] for record in result])

        # Assemble sub_categories + attach salience
        for d_name, d_data in domains.items():
            subs = sub_artifact_counts.get(d_name, {})
            e_subs = sub_entity_counts.get(d_name, {})
            d_data["sub_categories"] = [
                {
                    "name": sub,
                    "artifact_count": a_cnt,
                    "entity_count": e_subs.get(sub, 0),
                }
                for sub, a_cnt in sorted(subs.items())
            ]
            d_data["salience"] = round(salience_by_domain.get(d_name, 0.0), 4)

    # Sort by salience desc (the 6.1 model), falling back to entity_count when
    # salience is absent (pre-job) so the pre-derivation order is unchanged.
    sorted_domains = sorted(
        domains.values(),
        key=lambda d: (-d.get("salience", 0.0), -d["entity_count"], d["name"]),
    )

    return {
        "domains": sorted_domains,
        "uncategorized_entities": uncategorized_entities,
        "derived_at": derived_at,
    }


def _sources_taxonomy_domains() -> list[str]:
    """Domains the Sources taxonomy may show.

    ``owner_domains()`` is ``config.DOMAINS`` without operational corpora
    (``anneal_*``, ``boardroom_*``, ``trading``). ``canary_client_domain`` is
    not operational — a retrieval that names it still reaches it — but it is
    client-internal, the same set the wiki browse view hides, and must not
    reach this tree. Membership of ``operational_domains()`` is left as it is.
    """
    from app.db.neo4j.wiki import CLIENT_INTERNAL_DOMAINS  # noqa: PLC0415
    from utils.domain_privacy import owner_domains  # noqa: PLC0415

    hidden = CLIENT_INTERNAL_DOMAINS
    return [name for name in owner_domains() if name not in hidden]


def get_taxonomy(driver) -> dict[str, Any]:
    """Return the owner taxonomy tree (domains, sub-categories, tags).

    Domain, sub-category, and tag counts cover artifacts that belong to an
    allowed domain. A tag used only by operational or client-internal
    artifacts has no such row and is omitted.
    """
    allowed = _sources_taxonomy_domains()
    domains: dict[str, Any] = {}
    tags: list[dict[str, Any]] = []

    with driver.session() as session:
        result = session.run(
            "MATCH (d:Domain) "
            "WHERE d.name IN $domains "
            "OPTIONAL MATCH (a:Artifact)-[:BELONGS_TO]->(d) "
            "RETURN d.name AS name, d.description AS description, d.icon AS icon, "
            "count(a) AS artifact_count "
            "ORDER BY d.name",
            domains=allowed,
        )
        for record in result:
            domains[record["name"]] = {
                "description": record["description"] or "",
                "icon": record["icon"] or "file",
                "sub_categories": [],
                "artifact_count": record["artifact_count"],
            }

        result = session.run(
            "MATCH (sc:SubCategory)-[:BELONGS_TO]->(d:Domain) "
            "WHERE d.name IN $domains "
            "OPTIONAL MATCH (a:Artifact)-[:CATEGORIZED_AS]->(sc) "
            "RETURN sc.label AS label, d.name AS domain, count(a) AS artifact_count "
            "ORDER BY d.name, sc.label",
            domains=allowed,
        )
        for record in result:
            domain_name = record["domain"]
            if domain_name in domains:
                domains[domain_name]["sub_categories"].append({
                    "name": record["label"],
                    "artifact_count": record["artifact_count"],
                })

        # Count a tag only on artifacts that BELONGS_TO an allowed domain.
        # A tag that only tags operational or client-internal artifacts
        # produces no row and stays out of the top 200.
        result = session.run(
            "MATCH (a:Artifact)-[:TAGGED_WITH]->(t:Tag) "
            "MATCH (a)-[:BELONGS_TO]->(d:Domain) "
            "WHERE d.name IN $domains "
            "WITH t, count(DISTINCT a) AS usage_count "
            "RETURN t.name AS name, usage_count "
            "ORDER BY usage_count DESC "
            "LIMIT 200",
            domains=allowed,
        )
        tags = [
            {"name": record["name"], "usage_count": record["usage_count"]}
            for record in result
        ]

    return {"domains": domains, "tags": tags}


def create_domain(
    driver,
    name: str,
    description: str = "",
    icon: str = "file",
    sub_categories: list[str] | None = None,
) -> dict[str, Any]:
    """Create a new domain with optional sub-categories."""
    now = utcnow_iso()
    subs = sub_categories or ["general"]

    with driver.session() as session:
        session.run(
            "MERGE (d:Domain {name: $name}) "
            "ON CREATE SET d.description = $desc, d.icon = $icon, d.created_at = $now",
            name=name,
            desc=description,
            icon=icon,
            now=now,
        )
        for sub in subs:
            sc_name = f"{name}/{sub}"
            session.run(
                "MERGE (sc:SubCategory {name: $sc_name}) "
                "ON CREATE SET sc.domain = $domain, sc.label = $label, sc.created_at = $now "
                "WITH sc "
                "MATCH (d:Domain {name: $domain}) "
                "MERGE (sc)-[:BELONGS_TO]->(d)",
                sc_name=sc_name,
                domain=name,
                label=sub,
                now=now,
            )

    logger.info(f"Created domain '{name}' with {len(subs)} sub-categories")
    return {"name": name, "description": description, "icon": icon, "sub_categories": subs}


def create_sub_category(
    driver,
    domain: str,
    label: str,
) -> dict[str, str]:
    """Add a sub-category to an existing domain."""
    now = utcnow_iso()
    sc_name = f"{domain}/{label}"

    with driver.session() as session:
        result = session.run(
            "MATCH (d:Domain {name: $domain}) RETURN d.name AS name",
            domain=domain,
        )
        if not result.single():
            raise ValueError(f"Domain not found: {domain}")

        session.run(
            "MERGE (sc:SubCategory {name: $sc_name}) "
            "ON CREATE SET sc.domain = $domain, sc.label = $label, sc.created_at = $now "
            "WITH sc "
            "MATCH (d:Domain {name: $domain}) "
            "MERGE (sc)-[:BELONGS_TO]->(d)",
            sc_name=sc_name,
            domain=domain,
            label=label,
            now=now,
        )

    logger.info(f"Created sub-category '{domain}/{label}'")
    return {"domain": domain, "sub_category": label}


def list_tags(driver, limit: int = 100) -> list[dict[str, Any]]:
    """List all tags with usage counts, sorted by popularity."""
    with driver.session() as session:
        result = session.run(
            "MATCH (t:Tag) "
            "OPTIONAL MATCH (a:Artifact)-[:TAGGED_WITH]->(t) "
            "RETURN t.name AS name, count(a) AS usage_count "
            "ORDER BY count(a) DESC "
            "LIMIT $limit",
            limit=limit,
        )
        return [
            {"name": record["name"], "usage_count": record["usage_count"]}
            for record in result
        ]


def count_tags(driver) -> int:
    """Total distinct :Tag count, unbounded — WB-23: list_tags caps at
    `limit` (router max 500) with no way to tell the page was cut off."""
    with driver.session() as session:
        result = session.run("MATCH (t:Tag) RETURN count(t) AS total")
        record = result.single()
        return record["total"] if record else 0


def update_artifact_taxonomy(
    driver,
    artifact_id: str,
    sub_category: str | None = None,
    tags_json: str | None = None,
) -> dict[str, Any]:
    """Update an artifact's sub-category and/or tags."""
    now = utcnow_iso()

    with driver.session() as session:
        result = session.run(
            "MATCH (a:Artifact {id: $aid}) RETURN a.domain AS domain, "
            "a.sub_category AS sub_category, a.tags AS tags",
            aid=artifact_id,
        )
        record = result.single()
        if not record:
            raise ValueError(f"Artifact not found: {artifact_id}")

        domain = record["domain"]

        if sub_category is not None:
            session.run(
                "MATCH (a:Artifact {id: $aid}) "
                "SET a.sub_category = $sc, a.modified_at = $now",
                aid=artifact_id,
                sc=sub_category,
                now=now,
            )
            session.run(
                "MATCH (a:Artifact {id: $aid})-[r:CATEGORIZED_AS]->() DELETE r",
                aid=artifact_id,
            )
            sc_name = f"{domain}/{sub_category}"
            session.run(
                "MATCH (a:Artifact {id: $aid}), (sc:SubCategory {name: $sc_name}) "
                "MERGE (a)-[:CATEGORIZED_AS]->(sc)",
                aid=artifact_id,
                sc_name=sc_name,
            )

        if tags_json is not None:
            session.run(
                "MATCH (a:Artifact {id: $aid}) "
                "SET a.tags = $tags, a.modified_at = $now",
                aid=artifact_id,
                tags=tags_json,
                now=now,
            )
            session.run(
                "MATCH (a:Artifact {id: $aid})-[r:TAGGED_WITH]->() DELETE r",
                aid=artifact_id,
            )
            try:
                tag_list = json.loads(tags_json) if tags_json else []
            except (json.JSONDecodeError, TypeError):
                tag_list = []
            clean_tags = [t.strip().lower() for t in tag_list if t.strip()]
            if clean_tags:
                session.run(
                    "UNWIND $tags AS tag_name "
                    "MERGE (t:Tag {name: tag_name}) "
                    "ON CREATE SET t.created_at = $now, t.usage_count = 1 "
                    "ON MATCH SET t.usage_count = t.usage_count + 1 "
                    "WITH t "
                    "MATCH (a:Artifact {id: $aid}) "
                    "MERGE (a)-[:TAGGED_WITH]->(t)",
                    tags=clean_tags,
                    aid=artifact_id,
                    now=now,
                )

    return {"artifact_id": artifact_id, "sub_category": sub_category, "tags": tags_json}
